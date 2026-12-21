"""当前分区的离线复核。修正记录与来源、历史快照及专辑决定分表保存。"""

import re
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


def _issue(row):
    key, left, right = row["field"], row["left"], row["right"]
    candidate, confidence, reason = rules.inspect_field(key, left, right)
    if row["label"] == "标准化后一致" and key in rules.NUMERIC:
        candidate, confidence, reason = row["a"], "高", "数值格式，保留原始单位及总数"
    if row["label"] == "疑似错误" and left and rules.validity(key, left) != "有效":
        reason = reason or "原曲数值异常"
        confidence = "待核实"
    diagnosis = rules.diagnosis(key, left, right, row["evidence"], candidate)
    if diagnosis:
        row["diagnosis"] = diagnosis
        reason = diagnosis + "；" + reason if reason else diagnosis
        if "保留完整详情" in diagnosis or "版本冲突" in diagnosis:
            row["protected"] = True
            confidence = "待核实"
    if row["label"] == "可补全" and rules.safe_candidate(key, left, right):
        candidate, confidence, reason = left, "人工确认后补全", "原曲有效且详情缺失"
        row["reliable"] = True
    if not reason or left == right and candidate:
        return False
    row.update(
        candidate=candidate,
        confidence=confidence,
        reason=reason,
    )
    return True


def _search_row(sid, v):
    res = v.get("资源", {})
    trace = v.get("搜索证据", {})
    notes = []
    branches = {}
    for branch, src in (("直连", "search3"), ("网关", "网关搜索")):
        status = res.get(branch + " search3") or ("已命中" if src in v else "未验证")
        detail = trace.get(branch, "未留查询过程")

        segments = []
        for part in detail.split("；"):
            m = re.fullmatch(
                r"关键词 (.*?) · 偏移 (\d+) · ((?:\d+ 条 · )?(?:无结果|重复页|ID 命中|同名异曲|其他结果|请求异常))",
                part,
            )
            if m:
                segments.append(f"摘要 {digest(sid, m[1])[:10]} · 偏移 {m[2]} · {m[3]}")
        branches[branch] = (
            status
            + " · "
            + (
                "；".join(segments)
                or ("无查询词" if detail == "无查询词" else "未留可用查询过程")
            )
        )
        outcome = (
            "恢复命中"
            if status == "已命中"
            else "请求异常"
            if "请求异常" in detail or status not in ("未命中 ID", "未验证")
            else "同名异曲"
            if "同名异曲" in detail
            else "分页限制"
            if "重复页" in detail
            or re.search(r"偏移 [1-9]\d* · [1-9]\d* 条 · 其他结果", detail)
            else "无结果"
            if "无结果" in detail and "其他结果" not in detail
            else "未知"
        )
        branches[branch] = outcome + " · " + branches[branch]
        notes.append(f"{branch} {branches[branch]}")
    return {
        "sid": sid,
        "detail": "详情已验证" if "getSong" in v else "详情未验证",
        "reason": "；".join(notes),
        **branches,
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
    formats = dict(
        db.execute(
            """SELECT sid,fmt FROM (SELECT w.sid,w.fmt,row_number() OVER(PARTITION BY w.sid ORDER BY task DESC) n FROM work w JOIN tasks t ON t.id=w.task WHERE t.scope=? AND json_type(w.evidence,'$.原曲')='object') WHERE n=1""",
            (cmd.scope,),
        )
    )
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
                        "fmt": formats.get(sid, "未知"),
                        "probe": evidence.get("探测", ""),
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
        if v.get("搜索证据", {}).get("模式") == "独立回查":
            groups["搜索回查结果"].append(_search_row(sid, v))
        rows = []
        for key in rules.FIELDS:
            left = (
                None
                if raw is None or key == "duration" and key not in raw
                else raw.get(key, "")
            )
            right = v["getSong"].get(key, "") if "getSong" in v else None
            row = dict(sid=sid, **quality.assessment(key, left, right))
            row["evidence"] = evidence.get(
                key, evidence.get("核查", "旧记录无标签来源证据")
            )
            row["format"] = evidence.get("格式", "未知")
            row["probe"] = evidence.get("探测", "")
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
            if _issue(row):
                if row.get("diagnosis"):
                    totals[row["diagnosis"]] += 1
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


def _prior(db, run):
    if run is None:
        return {}
    return {
        (r["sid"], r["field"]): dict(r)
        for r in db.execute(
            "SELECT c.* FROM corrections c JOIN run_items i ON i.signature=c.signature WHERE i.run=?",
            (run,),
        )
    }


def _diff(groups, baseline):
    for row in groups["修正候选"]:
        old = baseline.pop((row["sid"], row["field"]), None)
        if not old:
            change = "新增"
        elif (old["original"], old["target"]) != (row["left"], row["right"]) or (
            old["evidence_hash"]
            and old["evidence_hash"] != digest(row["evidence"], row["format"])
        ):
            change = "证据变化"
        elif (old["candidate"], old["confidence"], old["reason"]) != (
            row["candidate"],
            row["confidence"],
            row["reason"],
        ):
            change = "规则变化"
        else:
            change = "未变"
        row["change"] = change
        row["previous"] = old["candidate"] if old else None
        row["previousRule"] = old["reason"] if old else None
        groups["规则对比"].append(row)
    for old in baseline.values():
        groups["规则对比"].append(
            {
                "sid": old["sid"],
                "field": old["field"],
                "previous": old["candidate"],
                "previousRule": old["reason"],
                "change": "撤销",
                "reason": "当前证据不再产生该候选",
            }
        )


def _batch(db, cmd, now, current, run, rows):
    if (
        not current
        or not cmd.keys
        or len(set(cmd.keys)) != len(cmd.keys)
        or cmd.reason not in ("确认", "撤销")
    ):
        raise Failure(409, "selection_changed")
    for key in cmd.keys:
        r = rows.get(key)
        if not r or not r.get("reliable") or r.get("protected"):
            raise Failure(409, "selection_changed")
        before, after = ("", "确认") if cmd.reason == "确认" else ("确认", "")
        if not db.execute(
            "UPDATE corrections SET decision=?,stamp=? WHERE scope=? AND signature=? AND decision=?",
            (after, now, cmd.scope, key, before),
        ).rowcount:
            raise Failure(409, "selection_changed")
    db.execute("UPDATE correction_runs SET stamp=? WHERE id=?", (now, run[0]))


def _record(db, cmd, groups):
    rows = groups["修正候选"]
    scope = cmd.scope
    previous = db.execute(
        "SELECT id,signature,stamp FROM correction_runs WHERE scope=? AND active=1",
        (scope,),
    ).fetchone()
    prior = _prior(db, previous[0] if previous else None)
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
            r["evidence"],
            r["format"],
            r["confidence"],
            rules.VERSION,
        )
        fingerprints[key] = r
    signature = digest(scope, rules.VERSION, sorted(fingerprints))
    token = digest(signature, tuple(previous) if previous else None)
    now = max(time.time_ns() // 1000000, previous[2] + 1 if previous else 0)
    if (
        cmd.action in ("reparse", "undo_corrections", "review_decision", "review_batch")
        and cmd.token != token
    ):
        raise Failure(409, "selection_changed")
    if cmd.action == "undo_corrections":
        db.execute("UPDATE correction_runs SET active=0 WHERE scope=?", (scope,))
        if previous:
            history = db.execute(
                "SELECT id,prior FROM correction_history WHERE scope=? AND run=? ORDER BY id DESC LIMIT 1",
                (scope, previous[0]),
            ).fetchone()
            if history:
                db.execute(
                    "UPDATE correction_runs SET active=1,stamp=? WHERE id=? AND scope=?",
                    (now, history[1], scope),
                )
                db.execute("DELETE FROM correction_history WHERE id=?", (history[0],))
        return {}
    if (
        cmd.action == "reparse"
        and (rows or previous)
        and (not previous or previous[1] != signature)
    ):
        db.execute("UPDATE correction_runs SET active=0 WHERE scope=?", (scope,))
        db.execute(
            """INSERT INTO correction_runs(scope,version,signature,stamp,active) VALUES(?,?,?,?,1)
            ON CONFLICT(scope,signature) DO UPDATE SET active=1,stamp=excluded.stamp""",
            (scope, rules.VERSION, signature, now),
        )
        prior_run = previous[0] if previous else None
        previous = db.execute(
            "SELECT id,signature,stamp FROM correction_runs WHERE scope=? AND active=1",
            (scope,),
        ).fetchone()
        db.executemany(
            """INSERT OR IGNORE INTO corrections(scope,sid,source,field,signature,version,original,target,candidate,reason,confidence,stamp,evidence_hash)
          VALUES(?,?,'原曲',?,?,?,?,?,?,?,?,?,?)""",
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
                    digest(r["evidence"], r["format"]),
                )
                for k, r in fingerprints.items()
            ],
        )
        db.executemany(
            "INSERT OR IGNORE INTO run_items VALUES(?,?)",
            [(previous[0], k) for k in fingerprints],
        )
        db.execute(
            "INSERT INTO correction_history(scope,prior,run) VALUES(?,?,?)",
            (scope, prior_run, previous[0]),
        )
        for k, r in fingerprints.items():
            old = prior.get((r["sid"], r["field"]))
            if (
                old
                and old["decision"]
                and (old["original"], old["target"]) == (r["left"], r["right"])
            ):
                decision = (
                    old["decision"]
                    if old["candidate"] == r["candidate"] and not r.get("protected")
                    else "需重新确认"
                )
                db.execute(
                    "UPDATE corrections SET decision=? WHERE signature=? AND decision=''",
                    (decision, k),
                )
    current = bool(previous and previous[1] == signature)
    if cmd.action == "review_batch":
        _batch(db, cmd, now, current, previous, fingerprints)
        return {}
    if cmd.action == "review_decision":
        if (
            not current
            or cmd.name not in fingerprints
            or cmd.reason not in ("确认", "拒绝", "")
            or cmd.reason == "确认"
            and (
                not fingerprints[cmd.name]["candidate"]
                or fingerprints[cmd.name].get("protected")
            )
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
        old = prior.get((r["sid"], r["field"]))
        if (
            not current
            and old
            and (old["original"], old["target"]) == (r["left"], r["right"])
        ):
            r["decision"] = old["decision"]
            if (
                old["decision"] == "确认"
                or not old["decision"]
                and old["confidence"] == "高"
            ):
                r["effective"] = old["candidate"]
        if current and (
            r["decision"] == "确认" or not r["decision"] and r["confidence"] == "高"
        ):
            r["effective"] = r["candidate"]
    baseline = previous[0] if previous else None
    if current:
        last = db.execute(
            "SELECT prior FROM correction_history WHERE scope=? AND run=? ORDER BY id DESC LIMIT 1",
            (scope, previous[0]),
        ).fetchone()
        baseline = last[0] if last else None
    old_version = db.execute(
        "SELECT version FROM correction_runs WHERE id=?", (baseline,)
    ).fetchone()
    _diff(groups, _prior(db, baseline))
    return {
        "baseline": old_version[0] if old_version else "无历史批次",
        "token": token,
        "active": current,
        "run": previous[0] if previous else None,
        "changed": bool(previous and not current),
    }


def _page_rows(groups, selected, cmd):
    """用本分区已核验的字段补充当前页显示信息，不改动证据、导出或选曲 ID。"""
    page = selected[cmd.page * 40 : cmd.page * 40 + 40]
    songs = {row["sid"]: {} for row in page}
    for cell in groups["全部字段"]:
        song = songs.get(cell["sid"])
        if song is None:
            continue
        field = cell["field"]
        if field in ("title", "artist", "album"):
            song[field] = cell["right"] or cell["left"] or ""
        elif field == "duration" and cmd.stage == "时长未验证":
            song.update(field=field, left=None, right=cell["right"], label="待取样")
    return [{**row, **songs[row["sid"]]} for row in page]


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
    status = _record(db, cmd, groups)
    if cmd.action in ("reparse", "undo_corrections", "review_decision", "review_batch"):
        return {"ok": True}
    confirmed = {
        (r["sid"], r["field"])
        for r in groups["修正候选"]
        if r.get("effective") and r["decision"] == "确认" and r["right"] == ""
    }
    online = {
        (s, k)
        for s, k in db.execute(
            "SELECT t.sid,c.field FROM online_current c JOIN tracks t ON t.id=c.track WHERE t.scope=?",
            (cmd.scope,),
        )
    }
    for item in groups["补全需求"]:
        if (item["sid"], item["field"]) in confirmed:
            item["reason"] = "内部可靠候选"
        if (item["sid"], item["field"]) in online:
            item["reason"] = "在线已补全"
        groups[item["reason"]].append(item)
    totals["生效派生值"] = sum(bool(r.get("effective")) for r in groups["修正候选"])
    totals["已确认补全"] = len(confirmed)
    for r in groups["修正候选"]:
        if r.get("reliable") and r["decision"] == "拒绝":
            totals["已拒绝补全"] += 1
        if r.get("reliable") and r["decision"] in ("", "确认"):
            groups["已确认候选" if r["decision"] else "可批量确认"].append(r)
    categories = {
        k: {"fields": len(v), "tracks": len({i["sid"] for i in v})}
        for k, v in groups.items()
    }
    if export:
        return _export(db, cmd, groups, totals, counts, songs, categories, status)
    selected = groups.get(cmd.stage or "修正候选", [])
    if cmd.missing:
        if cmd.stage == "时长未验证":
            selected = [
                r for r in selected if f"{r['fmt']} · {r['reason']}" == cmd.missing
            ]
        elif cmd.stage == "规则对比":
            selected = [r for r in selected if r["change"] == cmd.missing]
        else:
            selected = [r for r in selected if r.get("field") == cmd.missing]
    return dict(
        **status,
        changes=Counter(r["change"] for r in groups["规则对比"]),
        durations=Counter(f"{r['fmt']} · {r['reason']}" for r in groups["时长未验证"]),
        version=rules.VERSION,
        totals=totals,
        stats=counts,
        songs=songs,
        categories=categories,
        total=len(selected),
        rows=_page_rows(groups, selected, cmd),
    )


def _export(db, cmd, groups, totals, counts, songs, categories, status):
    from .investigation import analyze

    report = analyze(db, cmd)
    result = [
        dict(section="汇总", baseline=status["baseline"], **totals),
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
        "规则对比",
        "补全需求",
        "搜索未命中",
        "搜索异常",
        "搜索回查结果",
        "搜索轨号待核实",
        "原曲未验证",
        "时长未验证",
        "无标签",
    ):
        for row in groups[section]:
            clean = {k: v for k, v in row.items() if k != "key"}
            if section.startswith("搜索") and section != "搜索轨号待核实":
                clean["reason"] = "检索词已脱敏"
            result.append(dict(section=section, **clean))
    return [dict(version=rules.VERSION, **r) for r in result]
