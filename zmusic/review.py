"""当前分区的离线复核。修正记录与来源、历史快照及专辑决定分表保存。"""

import time
from collections import Counter, defaultdict
from decimal import Decimal

from . import quality, rules
from .investigation import _samples
from .settings import Failure
from .storage import digest

MIGRATION = """
BEGIN;
CREATE TABLE correction_runs(
 id INTEGER PRIMARY KEY,scope TEXT NOT NULL,version TEXT NOT NULL,
 signature TEXT NOT NULL,stamp INTEGER NOT NULL,active INTEGER NOT NULL,
 UNIQUE(scope,signature));
CREATE UNIQUE INDEX active_correction ON correction_runs(scope) WHERE active=1;
CREATE TABLE corrections(
 scope TEXT NOT NULL,sid TEXT NOT NULL,source TEXT NOT NULL,field TEXT NOT NULL,
 signature TEXT PRIMARY KEY,version TEXT NOT NULL,original TEXT,target TEXT,
 candidate TEXT,reason TEXT,confidence TEXT,decision TEXT DEFAULT '',stamp INTEGER);
CREATE TABLE run_items(run INTEGER REFERENCES correction_runs,signature TEXT REFERENCES corrections,
 PRIMARY KEY(run,signature));
PRAGMA user_version=5;
COMMIT;
"""


def _issue(row, source_data):
    key, left, right = row["field"], row["left"], row["right"]
    candidate, confidence, reason = rules.inspect_field(key, left, right)
    if row["label"] == "标准化后一致" and key in rules.NUMERIC:
        candidate, confidence, reason = row["a"], "高", "数值格式，保留原始单位及总数"
    if row["label"] == "疑似错误" and left and rules.validity(key, left) != "有效":
        reason = reason or "原曲数值异常"
        confidence = "待核实"
    if not reason or left == right and candidate:
        return False
    row.update(
        candidate=candidate,
        confidence=confidence,
        reason=reason,
        evidence=source_data.get(key, "旧记录无标签来源证据"),
    )
    return True


def _search_row(sid, v):
    res = v.get("资源", {})
    trace = v.get("搜索证据", {})
    notes = []
    for branch, src in (("直连", "search3"), ("网关", "网关搜索")):
        status = res.get(branch + " search3") or ("已命中" if src in v else "未验证")
        detail = trace.get(branch, "未留查询过程")
        notes.append(f"{branch} {status} · {detail}")
    return {
        "sid": sid,
        "detail": "详情已验证" if "getSong" in v else "详情未验证",
        "reason": "；".join(notes),
    }


def _needs(v, fields, reusable):
    for row in fields:
        key = row["field"]
        if row["right"] is None:
            yield key, "未完全验证"
        elif row["right"] == "":
            if row["label"] == "可补全":
                yield key, "内部可靠候选"
            elif row["left"] is None:
                yield key, "未完全验证"
            elif row["left"] or key == "track" and v.get("search3", {}).get("track"):
                yield key, "待核实"
            else:
                yield key, "仍需在线补全"
    res = v.get("资源", {})
    cover = res.get("直连 getCoverArt")
    if cover != "可用":
        if cover not in ("缺少引用", "无效图片", "无资源"):
            yield "coverArt", "未完全验证"
        elif "可用" in (res.get("内嵌封面"), res.get("伴随封面")):
            yield "coverArt", "内部可靠候选"
        elif reusable:
            yield "coverArt", "待核实"
        else:
            yield "coverArt", "仍需在线补全"
    statuses = [s for k, s in res.items() if "Lyrics" in k or k in ("内嵌歌词", "LRC")]
    if not any(s in ("同步歌词", "纯文本", "可用") for s in statuses):
        yield (
            "lyrics",
            "仍需在线补全"
            if statuses and all(s == "无资源" for s in statuses)
            else "未完全验证",
        )


def _data(db, cmd):
    groups = defaultdict(list)
    covers = quality.covers(db, cmd, targets_only=True)
    failures = dict(
        db.execute(
            """SELECT sid,reason FROM (SELECT s.sid,s.reason,
       row_number() OVER(PARTITION BY s.sid ORDER BY task DESC) n
       FROM stages s JOIN tasks t ON t.id=s.task
       WHERE t.scope=? AND s.stage='原曲' AND s.status='失败') WHERE n=1""",
            (cmd.scope,),
        )
    )
    counts = Counter()
    totals = Counter()
    songs = defaultdict(set)
    for sid, v, _, state, _ in _samples(db, cmd):
        if state == "待确认":
            continue
        totals["样本"] += 1
        raw = v.get("原曲")
        evidence = v.get("标签证据", {})
        if raw is None:
            reason = (
                "读取失败 · " + failures[sid]
                if sid in failures
                else "原曲未验证 · 缺少阶段证据"
            )
            groups["原曲未验证"].append({"sid": sid, "reason": reason})
        else:
            totals["原曲已验证"] += 1
            if not set(raw) - {"duration"}:
                groups["无标签"].append(
                    {"sid": sid, "reason": "已读取，未发现支持的标签"}
                )
            if "duration" not in raw:
                groups["时长未验证"].append(
                    {
                        "sid": sid,
                        "reason": evidence.get("duration", "旧记录未留时长解析原因"),
                    }
                )
        if any(k.endswith(" search3") for k in v.get("资源", {})):
            item = _search_row(sid, v)
            category = (
                "搜索未命中"
                if any(
                    v["资源"].get(k + " search3") == "未命中 ID"
                    for k in ("直连", "网关")
                )
                else "搜索异常"
            )
            groups[category].append(item)
        rows = []
        for key in rules.FIELDS:
            left = (
                None
                if raw is None or key == "duration" and key not in raw
                else raw.get(key, "")
            )
            right = v["getSong"].get(key, "") if "getSong" in v else None
            row = dict(sid=sid, **quality.assessment(key, left, right))
            rows.append(row)
            counts[row["label"]] += 1
            if all(rules.validity(key, row[k]) == "有效" for k in ("left", "right")):
                totals["双方有效"] += 1
                if row["label"] == "完全一致":
                    totals["有效一致"] += 1
            if row["layer"]:
                layer = row["layer"]
                totals[layer] += 1
                totals["原始冲突"] += 1
                songs[layer].add(sid)
                songs["原始冲突"].add(sid)
                groups[layer].append(row)
            if (
                key == "duration"
                and row["a"]
                and row["b"]
                and row["label"] != "疑似错误"
            ):
                delta = Decimal(row["a"]) - Decimal(row["b"])
                row["delta"] = format(delta, "f")
                bucket = (
                    "相同"
                    if not delta
                    else "原曲长 1 秒内"
                    if 0 < delta <= 1
                    else "原曲短 1 秒内"
                    if -1 <= delta < 0
                    else "超过 1 秒"
                )
                totals[bucket] += 1
            if _issue(row, evidence):
                groups["修正候选"].append(row)
                if row["confidence"] == "待核实":
                    groups["需取样"].append(row)
            groups["全部字段"].append(row)
        for field, status in _needs(v, rows, sid in covers):
            item = {"sid": sid, "field": field, "reason": status}
            groups["补全需求"].append(item)
            if status != "未完全验证":
                groups["原始缺失"].append(item)
    for r in quality.sequences(db, cmd, all_rows=True):
        if "详情缺失" in r["flags"]:
            groups["搜索轨号待核实"].append(
                {
                    "sid": r["sid"],
                    "field": "track",
                    "left": r["refs"][0],
                    "right": r["refs"][1],
                    "reason": " · ".join(r["flags"])
                    + f" · 文件序号 {r['prefix'] or '未知'} · 碟号 {r['disc'] or '未知'}",
                }
            )
    totals["可复用封面"] = len(covers)
    totals["候选专辑"] = len(set(covers.values()))
    totals["涉及曲目"] = len({r["sid"] for r in groups["修正候选"]})
    return groups, totals, counts, {k: len(v) for k, v in songs.items()}


def _record(db, cmd, rows):
    scope = cmd.scope
    previous = db.execute(
        "SELECT id,signature,stamp FROM correction_runs WHERE scope=? AND active=1",
        (scope,),
    ).fetchone()
    fingerprints = {}
    for r in rows:
        key = digest(
            scope,
            r["sid"],
            "原曲",
            r["field"],
            r["left"],
            r["right"],
            r["candidate"],
            r["reason"],
            rules.VERSION,
        )
        fingerprints[key] = r
    signature = digest(scope, rules.VERSION, sorted(fingerprints))
    token = digest(signature, tuple(previous) if previous else None)
    now = time.time_ns() // 1000000
    if (
        cmd.action in ("reparse", "undo_corrections", "review_decision")
        and cmd.token != token
    ):
        raise Failure(409, "selection_changed")
    if cmd.action == "undo_corrections":
        db.execute("UPDATE correction_runs SET active=0 WHERE scope=?", (scope,))
        previous = None
    if cmd.action == "reparse" and rows and (not previous or previous[1] != signature):
        db.execute("UPDATE correction_runs SET active=0 WHERE scope=?", (scope,))
        db.execute(
            """INSERT INTO correction_runs(scope,version,signature,stamp,active) VALUES(?,?,?,?,1)
            ON CONFLICT(scope,signature) DO UPDATE SET active=1,stamp=excluded.stamp""",
            (scope, rules.VERSION, signature, now),
        )
        previous = db.execute(
            "SELECT id,signature,stamp FROM correction_runs WHERE scope=? AND active=1",
            (scope,),
        ).fetchone()
        db.executemany(
            """INSERT OR IGNORE INTO corrections(scope,sid,source,field,signature,version,original,target,candidate,reason,confidence,stamp)
          VALUES(?,?,'原曲',?,?,?,?,?,?,?,?,?)""",
            [
                (
                    scope,
                    r["sid"],
                    r["field"],
                    k,
                    rules.VERSION,
                    r["left"],
                    r["right"],
                    r["candidate"],
                    r["reason"],
                    r["confidence"],
                    now,
                )
                for k, r in fingerprints.items()
            ],
        )
        db.executemany(
            "INSERT OR IGNORE INTO run_items VALUES(?,?)",
            [(previous[0], k) for k in fingerprints],
        )
    current = bool(previous and previous[1] == signature)
    if cmd.action == "review_decision":
        if (
            not current
            or cmd.name not in fingerprints
            or cmd.reason not in ("确认", "拒绝", "")
            or cmd.reason == "确认"
            and not fingerprints[cmd.name]["candidate"]
        ):
            raise Failure(409, "selection_changed")
        db.execute(
            "UPDATE corrections SET decision=?,stamp=? WHERE scope=? AND signature=?",
            (cmd.reason, now, scope, cmd.name),
        )
        db.execute("UPDATE correction_runs SET stamp=? WHERE id=?", (now, previous[0]))
    saved = dict(
        db.execute("SELECT signature,decision FROM corrections WHERE scope=?", (scope,))
    )
    for k, r in fingerprints.items():
        r["key"] = k
        r["decision"] = saved.get(k, "")
        if current and (
            r["decision"] == "确认" or not r["decision"] and r["confidence"] == "高"
        ):
            r["effective"] = r["candidate"]
    return {
        "token": token,
        "active": current,
        "run": previous[0] if previous else None,
        "changed": bool(previous and not current),
    }


def overview(db, cmd, export=False):
    """用同一分区的完整样本做预览、批量记录和可撤销复核。"""
    if (
        not cmd.scope
        or cmd.tid
        or cmd.ids
        or cmd.latest
        or cmd.sources
        or (
            export
            and any((cmd.stage, cmd.missing, cmd.source, cmd.reason, cmd.host, cmd.fmt))
        )
    ):
        raise Failure(400, "invalid_input")
    groups, totals, counts, songs = _data(db, cmd)
    status = _record(db, cmd, groups["修正候选"])
    if cmd.action in ("reparse", "undo_corrections", "review_decision"):
        return {"ok": True}
    confirmed = {
        (r["sid"], r["field"])
        for r in groups["修正候选"]
        if r.get("effective") and r["decision"] == "确认" and r["right"] == ""
    }
    for item in groups["补全需求"]:
        if (item["sid"], item["field"]) in confirmed:
            item["reason"] = "内部可靠候选"
        groups[item["reason"]].append(item)
    totals["生效派生值"] = sum(bool(r.get("effective")) for r in groups["修正候选"])
    totals["已确认补全"] = len(confirmed)
    categories = {
        k: {"fields": len(v), "tracks": len({i["sid"] for i in v})}
        for k, v in groups.items()
    }
    if export:
        return _export(db, cmd, groups, totals, counts, songs, categories)
    selected = groups.get(cmd.stage or "修正候选", [])
    if cmd.missing:
        selected = [r for r in selected if r.get("field") == cmd.missing]
    return dict(
        **status,
        version=rules.VERSION,
        totals=totals,
        stats=counts,
        songs=songs,
        categories=categories,
        total=len(selected),
        rows=selected[cmd.page * 40 : cmd.page * 40 + 40],
    )


def _export(db, cmd, groups, totals, counts, songs, categories):
    from .investigation import analyze

    report = analyze(db, cmd)
    result = [
        dict(section="汇总", **totals),
        dict(section="字段分类", **counts),
        dict(section="冲突去重曲目", **songs),
    ]
    result.extend(dict(section="范围", category=k, **v) for k, v in categories.items())
    by_field = defaultdict(Counter)
    for row in groups["全部字段"]:
        key = row["field"]
        if row["layer"]:
            by_field[key]["原始冲突"] += 1
            by_field[key][row["layer"]] += 1
        by_field[key]["生效派生值"] += int(bool(row.get("effective")))
    for row in groups["补全需求"]:
        by_field[row["field"]][row["reason"]] += 1
    result.extend(
        dict(section="按字段复核", field=k, **counts) for k, counts in by_field.items()
    )
    result.extend(
        dict(section="资源", field=k, **v) for k, v in report["assets"].items()
    )
    result.extend(
        dict(section="来源", field=k, source=src, **values)
        for k, stats in report["stats"].items()
        for src, values in stats.items()
    )
    for section in (
        "全部字段",
        "补全需求",
        "搜索未命中",
        "搜索异常",
        "搜索轨号待核实",
        "原曲未验证",
        "时长未验证",
        "无标签",
    ):
        for row in groups[section]:
            clean = {k: v for k, v in row.items() if k not in ("key", "evidence")}
            if section.startswith("搜索") and section != "搜索轨号待核实":
                clean["reason"] = "查询过程仅限后台查看"
            result.append(dict(section=section, **clean))
    return [dict(version=rules.VERSION, **r) for r in result]
