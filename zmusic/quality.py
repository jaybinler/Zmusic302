"""只读的元数据比较、专辑检查与资源摘要。"""

import json
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date
from functools import lru_cache

from opencc import OpenCC

from .catalog import quality
from .settings import Failure
from .storage import digest


@lru_cache(maxsize=1)
def _converter():
    return OpenCC("t2s")


def title_query(value):
    """只清除明确的数字序号前缀，保留版本信息。"""
    return re.sub(
        r"^\s*\d{1,3}\s*[.、_-]\s*(?=\D)", "", unicodedata.normalize("NFKC", value)
    ).strip()


def _number(key, text):
    if len(text) > 32:
        return ""
    if key == "year":
        match = re.fullmatch(r"(\d{4})(?:[-/.年]\d{1,2}(?:[-/.月]\d{1,2}日?)?)?", text)
        if match:
            try:
                date(*map(int, (re.findall(r"\d+", text) + ["1", "1"])[:3]))
            except ValueError:
                return ""
            return match[1]
    if key in ("track", "discNumber"):
        m = re.fullmatch(r"(\d+)(?:\s*/\s*(\d+))?", text)
        if m and (not m[2] or int(m[1]) <= int(m[2])):
            return str(int(m[1]))
    if key == "duration":
        m = re.fullmatch(r"(?:(\d+):)?(\d+(?:\.\d+)?)(?:s|秒)?", text)
        if m and (not m[1] or float(m[2]) < 60):
            return str(int(m[1] or 0) * 60 + float(m[2]))
    return ""


@lru_cache(maxsize=4096)
def normalize(key, value):
    """返回比较值与处理规则，绝不修改数据库原值。"""
    text = unicodedata.normalize("NFKC", value).casefold().strip()
    rules = []
    if text != value:
        rules.append("全半角、大小写或空白")
    if key in ("duration", "year", "track", "discNumber"):
        return _number(key, text), ["秒" if key == "duration" else "数值格式"]
    if key == "title" and title_query(text) != text:
        text = title_query(text)
        rules.append("序号前缀")
    simplified = _converter().convert(text)
    if simplified != text:
        rules.append("简繁体")
    if key in ("artist", "albumArtist"):
        parts = sorted(
            s.strip() for s in re.split(r"[,、;/&]| feat\.? ", simplified) if s.strip()
        )
        if len(parts) > 1:
            rules.append("多人分隔或顺序")
        simplified = "|".join(parts)
    cleaned = re.sub(r"[\s,。.:;!？?·'’\"()（）【】_-]+", "", simplified)
    if cleaned != simplified:
        rules.append("标点或空白")
    return cleaned, rules


def classify(key, left, right):
    """左侧为候选来源，右侧为目标来源。时长一秒内只提示，不自动写入。"""
    if left is None or right is None:
        return "未验证", "", "", "来源未核验"
    a, ra = normalize(key, left)
    b, rb = normalize(key, right)
    rule = "、".join(dict.fromkeys(ra + rb))
    if any(
        raw and (not val or val in ("0", "0.0") or key == "year" and int(val) < 1000)
        for raw, val in ((left, a), (right, b))
    ):
        label, rule = "疑似错误", "零值或格式异常"
    elif left == right:
        label = "完全一致"
    elif not right:
        label = "可补全"
    elif not left:
        label, rule = "需要人工复核", "候选来源缺失"
    elif (
        key in ("track", "discNumber")
        and "/" in left
        and "/" in right
        and left.split("/")[-1].strip() != right.split("/")[-1].strip()
    ):
        label, rule = "需要人工复核", "总数不一致"
    elif a == b:
        label = "标准化后一致"
    elif key == "duration" and abs(float(a) - float(b)) <= 1:
        label, rule = "可接受差异", "相差不超过 1 秒（暂定）"
    elif key in ("title", "album") and set(
        re.findall("live|现场|remaster|重制|翻唱|伴奏|demo|原版", a)
    ) != set(re.findall("live|现场|remaster|重制|翻唱|伴奏|demo|原版", b)):
        label, rule = "版本冲突", "版本特征不同"
    else:
        label = "需要人工复核"
    return label, a, b, rule


def differences(db, cmd, export=False):
    """按来源、字段和类型筛选，导出与页面共用口径。"""
    from .investigation import _samples

    if cmd.source not in (
        "原曲",
        "search3",
        "网关搜索",
        "网关详情",
    ) or cmd.target not in ("getSong", "search3"):
        raise Failure(400, "invalid_input")
    counts = Counter()
    rows = []
    for sid, v, _, state, _ in _samples(db, cmd):
        if state in ("待处理", "跳过", "待确认"):
            continue
        for k in (
            "title",
            "artist",
            "album",
            "albumArtist",
            "duration",
            "year",
            "track",
            "discNumber",
        ):
            if cmd.missing and k != cmd.missing:
                continue

            def read(src, v=v, k=k):
                if (
                    src not in v
                    or src == "原曲"
                    and k == "duration"
                    and k not in v[src]
                ):
                    return None
                return v[src].get(k, "")

            l, r = read(cmd.source), read(cmd.target)
            label, a, b, rule = classify(k, l, r)
            counts[label] += 1
            if not cmd.reason or cmd.reason == label:
                rows.append(
                    {
                        "sid": sid,
                        "field": k,
                        "left": l,
                        "right": r,
                        "a": a,
                        "b": b,
                        "label": label,
                        "rule": rule,
                    }
                )
    return (
        rows
        if export
        else {
            "total": len(rows),
            "stats": counts,
            "rows": rows[cmd.page * 40 : cmd.page * 40 + 40],
        }
    )


def lyric_signature(text):
    """仅持久化正文和时间轴摘要，不留接口歌词全文。"""
    stamps = [
        int(m) * 60000 + int(s) * 1000 + int((f + "000")[:3])
        for m, s, f in re.findall(r"\[(\d{1,5}):(\d{1,2})(?:[.:](\d+))?\]", text)
    ]
    body = re.sub(r"\[[^]]*\]|\s+", "", text)
    return [digest(body), digest(stamps) if stamps else ""]


def insights(db, cmd):
    """只汇总当前分区，趋势使用同口径任务且不推算跨样本增幅。"""
    from .catalog import compare
    from .investigation import _samples

    totals = Counter()
    lyric_rows = []
    for sid, v, _, state, _ in _samples(db, cmd):
        if state == "待确认":
            continue
        res = v.get("资源", {})
        totals["曲目"] += 1
        if res.get("直连 getCoverArt") == "可用":
            totals["封面可用"] += 1
        if res.get("直连 getCoverArt") in ("可用", "无效图片", "缺少引用", "无资源"):
            totals["封面已验证"] += 1
        if "原曲" in v:
            totals["原曲已验证"] += 1
        methods = ["直连 getLyrics", "直连 getLyricsBySongId", "内嵌歌词", "LRC"]
        statuses = [res.get(k, "未验证") for k in methods]
        for name, status in zip(methods, statuses):
            group = status if status in ("同步歌词", "纯文本", "无资源") else "未验证"
            totals[name + " · " + group] += 1
        good = [x in ("同步歌词", "纯文本", "可用") for x in statuses]
        checked = [
            v for k, v in res.items() if "Lyrics" in k or k in ("LRC", "内嵌歌词")
        ]
        available = any(x in ("同步歌词", "纯文本", "可用") for x in checked)
        totals["有歌词"] += int(available)
        totals["歌词已验证"] += int(
            available or bool(checked) and all(x == "无资源" for x in checked)
        )
        flags = []
        if "同步歌词" in statuses and "纯文本" in statuses:
            flags.append("可升级同步")
        if good[0] != good[1] and statuses[0 if good[1] else 1] in (
            "无资源",
            "缺少引用",
        ):
            flags.append("仅 ID 接口命中" if good[1] else "仅传统接口命中")
        sig = dict(v.get("歌词指纹", {}))
        for src, ok in zip(("原曲", "伴随"), good[2:]):
            text = v.get(src, {}).get("lyrics")
            if ok and text:
                sig[src] = lyric_signature(text)
        for i, name in enumerate(("正文不同", "时间轴不同")):
            if len({p[i] for p in sig.values() if p[i]}) > 1:
                flags.append(name)
        if not sig:
            flags.append("未留指纹")
        for f in flags:
            totals[f] += 1
        lyric_rows.append({"sid": sid, "statuses": statuses, "flags": flags})
        possible = False
        for row in compare(v):
            c = row["cells"]
            k = row["field"]
            if (
                quality(k, c.get("原曲")) == "有效"
                and c.get("getSong") == ""
                and (k != "coverArt" or res.get("内嵌封面") == "可用")
            ):
                totals["可补全字段"] += 1
                possible = True
        totals["可补全曲目"] += int(possible)
    trend = []
    for task in db.execute(
        "SELECT id,started,kind FROM tasks WHERE scope=? AND status IN ('完成','部分失败') ORDER BY id DESC LIMIT 12",
        (cmd.scope,),
    ):
        row = db.execute(
            """SELECT count(*),sum(json_extract(evidence,'$.getSong.artist') IS NULL),sum(json_extract(evidence,'$.getSong.album') IS NULL),sum(json_extract(evidence,'$.getSong.coverArt') IS NULL) FROM work WHERE task=? AND json_type(evidence,'$.getSong')='object'""",
            (task[0],),
        ).fetchone()
        if row[0]:
            trend.append([*task, *row])
    return {
        "totals": totals,
        "trend": trend,
        "lyrics": lyric_rows[cmd.page * 40 : cmd.page * 40 + 40],
    }


def sequences(db, cmd):
    """保持专辑与碟号边界，不按名称自动认定归属。"""
    groups = defaultdict(list)
    for row in db.execute(
        """SELECT t.id,t.sid,t.summary,c.album FROM tracks t LEFT JOIN credits c ON c.track=t.id AND c.role='artist' WHERE t.scope=? AND t.review=0 ORDER BY t.id""",
        (cmd.scope,),
    ):
        v = json.loads(row["summary"])
        obs = {
            s: json.loads(d)
            for s, d in db.execute(
                "SELECT source,value FROM observations WHERE track=? AND verified=1",
                (row["id"],),
            )
        }
        refs = [obs.get(k, {}).get("track", "") for k in ("原曲", "search3", "getSong")]
        groups[(row["album"] or row["id"], v.get("discNumber", "未知"))].append(
            {
                "sid": row["sid"],
                "title": v.get("title"),
                "album": v.get("album"),
                "disc": v.get("discNumber"),
                "refs": refs,
                "prefix": obs.get("文件序号", {}).get("track"),
            }
        )
    rows = []
    for group in groups.values():
        nums = [_number("track", r["refs"][1]) for r in group]
        valid = {int(n) for n in nums if n and 0 < int(n) <= 999}
        missing = sorted(set(range(1, max(valid, default=0) + 1)) - valid)
        counts = Counter(nums)
        ordered = len(group) > 1 and nums == list(map(str, range(1, len(group) + 1)))
        for r, n in zip(group, nums):
            flags = []
            if not r["refs"][2] and r["refs"][1]:
                flags.append("详情缺失")
            if n and counts[n] > 1:
                flags.append("重复")
            if r["refs"][1] and (not n or not 0 < int(n) <= 999):
                flags.append("越界")
            if missing:
                flags.append("缺轨 " + ",".join(map(str, missing[:10])))
            if ordered:
                flags.append("疑似排序序号")
            if not r["disc"]:
                flags.append("碟号未知")
            rows.append(dict(**r, flags=flags))
    return {"total": len(rows), "rows": rows[cmd.page * 40 : cmd.page * 40 + 40]}


def covers(db, cmd):
    """仅允许有可靠专辑标识或人工确认的同分区关联提供图片。"""
    groups = defaultdict(dict)
    targets = []
    for r in db.execute(
        """SELECT t.id,t.sid,t.summary,c.album FROM tracks t JOIN credits c ON c.track=t.id AND c.role='artist' WHERE t.scope=? AND t.review=0 AND c.album IS NOT NULL AND (json_extract(t.summary,'$.albumId') IS NOT NULL OR EXISTS(SELECT 1 FROM decisions d WHERE d.track=t.id AND d.target=c.album AND d.accepted=1))""",
        (cmd.scope,),
    ):
        v = json.loads(r["summary"])
        resources = db.execute(
            "SELECT value FROM observations WHERE track=? AND source='资源' AND verified=1",
            (r["id"],),
        ).fetchone()
        res = json.loads(resources[0]) if resources else {}
        if not v.get("coverArt") or res.get("直连 getCoverArt") in (
            "无效图片",
            "无资源",
            "缺少引用",
        ):
            targets.append((r["sid"], r["album"], v.get("album")))
        for table, key in (("covers", "直连 getCoverArt"), ("assets", "内嵌封面")):
            if res.get(key) != "可用":
                continue
            asset = db.execute(
                f"SELECT preview FROM {table} WHERE track=?", (r["id"],)
            ).fetchone()
            if asset and asset[0]:
                groups[r["album"]].setdefault(
                    digest(asset[0]), (r["sid"], table, r["id"])
                )
    rows = [
        (s, a, n)
        for s, a, n in targets
        if any(ref[0] != s for ref in groups[a].values())
    ]
    result = []
    for sid, album, name in rows[cmd.page * 8 : cmd.page * 8 + 8]:
        refs = [ref for ref in groups[album].values() if ref[0] != sid]
        samples = []
        for source, table, tid in refs[:3]:
            preview = db.execute(
                f"SELECT preview FROM {table} WHERE track=?", (tid,)
            ).fetchone()[0]
            if table == "assets":
                import base64

                from .audit import thumbnail

                try:
                    preview = thumbnail(
                        base64.b64decode(preview.split(",", 1)[1], validate=True)
                    )
                except (ValueError, OSError, IndexError):
                    continue
            samples.append([source, preview])
        result.append(
            {"sid": sid, "name": name, "count": len(refs), "samples": samples}
        )
    return {"total": len(rows), "albums": len({a for _, a, _ in rows}), "rows": result}
