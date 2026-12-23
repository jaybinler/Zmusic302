"""任务快照、分区报告及人工专辑归属。"""

import json
import time
from collections import Counter, defaultdict

from . import audit
from .catalog import compare, quality
from .settings import Failure


def prepare(db, scope, kind, ids, options):
    """持久化选择范围，不保存认证参数。"""
    task = db.execute(
        "INSERT INTO tasks(id,scope,kind,status,started,options) VALUES((SELECT max(coalesce(max(id),0),(SELECT high FROM scan_sequence))+1 FROM tasks),?,?,'运行中',?,?)",
        (scope, kind, int(time.time()), json.dumps(options)),
    ).lastrowid
    if options.get("requestId") and not options.get("parent"):
        db.execute(
            "INSERT INTO request_keys VALUES(?,'scan',?,?)",
            (scope, options["requestId"], task),
        )
    db.execute("UPDATE scan_sequence SET high=?", (task,))
    db.executemany("INSERT INTO work(task,sid) VALUES(?,?)", ((task, s) for s in ids))
    if options.get("parent"):
        db.execute("INSERT INTO retry_links VALUES(?,?)", (task, options["parent"]))
    return task


def finish(db, task, sid, item, reason):
    """原子写入单曲快照与统计，重复提交不重复计数。"""
    state = "失败" if reason and "原曲" not in item["values"] else item["state"]
    db.execute("INSERT OR IGNORE INTO work(task,sid) VALUES(?,?)", (task, sid))
    if not db.execute(
        """UPDATE work SET state=?,fmt=?,audio=?,extra=?,evidence=?,errors=?,stamp=?
        WHERE task=? AND sid=? AND state='待处理'""",
        (
            state,
            item["fmt"],
            *item["meter"],
            json.dumps(item["values"], ensure_ascii=False),
            json.dumps(item["errors"], ensure_ascii=False),
            int(time.time()),
            task,
            sid,
        ),
    ).rowcount:
        return
    audit.record(db, task, sid, item)
    from . import workspace

    workspace.freeze(
        db, task, sid, "未返回" if item.get("absent") else state, item.get("change", "")
    )
    if reason:
        db.execute("INSERT INTO failures VALUES(?,?,?)", (task, sid, reason))
    if item.get("absent"):
        return
    db.execute(
        "UPDATE tasks SET done=done+1,bytes=bytes+? WHERE id=?",
        (sum(item["meter"]), task),
    )


def discover(db, task, scope, hits, incremental):
    """登记本页待处理 ID，首次发现时固定增量基线，重启后禁止把半成品当作沿用值。"""
    if not db.execute(
        "SELECT 1 FROM tasks WHERE id=? AND scope=?", (task, scope)
    ).fetchone():
        raise Failure(409, "no_task")
    keys = json.dumps(list(hits))
    known = {
        sid: (state, json.loads(raw or "{}"))
        for sid, state, raw in db.execute(
            "SELECT sid,state,frozen FROM work WHERE task=? AND sid IN (SELECT value FROM json_each(?))",
            (task, keys),
        )
    }
    prior = {}
    if incremental:
        prior = {
            r["sid"]: r
            for r in db.execute(
                """SELECT t.sid,t.identity,t.review,o.value,
        EXISTS(SELECT 1 FROM observations g WHERE g.track=t.id AND g.source='getSong' AND g.verified=1) verified
        FROM tracks t LEFT JOIN observations o ON o.track=t.id AND o.source='search3' AND o.verified=1
        WHERE t.scope=? AND t.sid IN (SELECT value FROM json_each(?))""",
                (scope, keys),
            )
        }
    pending = {}
    for sid, (summary, identity) in hits.items():
        state, info = known.get(sid, ("待处理", {}))
        if state != "待处理":
            continue
        if sid not in known:
            if incremental:
                row = prior.get(sid)
                if not row:
                    change = "新增"
                elif (
                    row["review"]
                    or not row["value"]
                    or not row["verified"]
                    or not row["identity"]
                    or not identity
                ):
                    change = "重新核实"
                elif row["identity"] != identity or json.loads(row["value"]) != summary:
                    change = "变化"
                else:
                    change = "未变化"
                info["change"] = change
            db.execute(
                "INSERT INTO work(task,sid,frozen) VALUES(?,?,?)",
                (task, sid, json.dumps(info)),
            )
        pending[sid] = info.get("change", "")
    return pending


def remaining(db, task, scope, full):
    """单列新一轮枚举中未返回的历史曲目，避免再次处理已提交的 ID。"""
    ids = [
        r[0]
        for r in db.execute(
            "SELECT sid FROM work WHERE task=? AND state='待处理' ORDER BY rowid",
            (task,),
        )
    ]
    if full:
        ids.extend(
            r[0]
            for r in db.execute(
                """SELECT sid FROM tracks t WHERE scope=?
        AND NOT EXISTS(SELECT 1 FROM work w WHERE w.task=? AND w.sid=t.sid)""",
                (scope, task),
            )
        )
    return ids


def restart(db, scope, tid):
    """枚举任务从第一页核对 ID，定向任务只处理未提交项。"""
    row = db.execute(
        "SELECT kind,status,options FROM tasks WHERE scope=? AND id=?", (scope, tid)
    ).fetchone()
    if (
        not row
        or row[0]
        not in ("full", "incremental", "tags", "probe", "companions", "search")
        or row[1] not in ("中断", "失败", "已取消")
    ):
        raise Failure(409, "no_task")
    ids = [
        r[0]
        for r in db.execute(
            "SELECT sid FROM work WHERE task=? AND state='待处理' ORDER BY rowid",
            (tid,),
        )
    ]
    options = json.loads(row[2])
    if row[0] in ("full", "incremental") and not options.get("parent"):
        if row[1] != "中断":
            raise Failure(409, "no_task")
        ids = []
    elif not ids:
        raise Failure(409, "no_task")
    db.execute(
        "UPDATE tasks SET status='运行中',ended=NULL,error='' WHERE id=?", (tid,)
    )
    return row[0], ids, options


def _samples(db, cmd):
    if cmd.tid or cmd.latest:
        tid = cmd.tid
        if cmd.latest:
            row = db.execute(
                "SELECT max(id) FROM tasks WHERE scope=? AND kind='probe'", (cmd.scope,)
            ).fetchone()
            tid = row[0]
        rows = db.execute(
            "SELECT work.* FROM work JOIN tasks ON tasks.id=task WHERE scope=? AND task=? ORDER BY work.rowid",
            (cmd.scope, tid),
        )
        found = False
        for r in rows:
            found = True
            yield (
                r["sid"],
                json.loads(r["evidence"]),
                json.loads(r["errors"]),
                r["state"],
                r["stamp"],
            )
        if not found:
            raise Failure(409, "no_snapshot")
        return
    wanted = set(cmd.ids)
    for r in db.execute(
        "SELECT id,sid,review FROM tracks WHERE scope=? ORDER BY id", (cmd.scope,)
    ):
        if wanted and r[1] not in wanted:
            continue
        rows = db.execute(
            "SELECT source,value,updated FROM observations WHERE track=? AND verified=1",
            (r[0],),
        ).fetchall()
        yield (
            r[1],
            {x[0]: json.loads(x[1]) for x in rows},
            {},
            "待确认" if r[2] else "当前",
            {x[0]: x[2] for x in rows},
        )


def _pair(cells, left, right):
    if left not in cells or right not in cells:
        return "无法比较"
    x, y = cells[left], cells[right]
    if not x and not y:
        return "双方缺失"
    if x == y:
        return "一致"
    if not x:
        return left + "缺失"
    if not y:
        return right + "缺失"
    return "值不同"


def analyze(db, cmd):
    """一次按曲目去重，按字段配对统计。仅为展开字段返回明细。"""
    from . import quality as comparisons
    from . import rules

    layers = Counter()
    stats = defaultdict(lambda: defaultdict(Counter))
    pairs = defaultdict(Counter)
    assets = defaultdict(Counter)
    eligible = Counter()
    details = []
    excluded = Counter()
    candidates = conflicts = tracks = total = lyrics = 0
    for sid, values, errors, state, stamp in _samples(db, cmd):
        total += 1
        if state in ("待处理", "待确认", "跳过"):
            excluded[state] += 1
            continue
        if not values:
            excluded["无有效证据"] += 1
        res = dict(values.get("资源", {}))
        original = values.get("原曲")
        if original is not None:
            res.setdefault("内嵌封面", "有引用" if original.get("coverArt") else "无")
            res.setdefault("内嵌歌词", "纯文本" if original.get("lyrics") else "无")
        if "getSong" in values:
            res["详情封面引用"] = "有" if values["getSong"].get("coverArt") else "无"
        if "coverArt" in values.get("音流", {}):
            res["音流封面"] = "已显示" if values["音流"]["coverArt"] else "未显示"
        for k, v in res.items():
            assets[k][v] += 1
        lyric_states = [
            v for k, v in res.items() if "Lyrics" in k or k in ("LRC", "内嵌歌词")
        ]
        available = any(v in ("纯文本", "同步歌词") for v in lyric_states)
        lyrics += int(available)
        assets["歌词去重"][
            "有歌词"
            if available
            else "已查来源无歌词"
            if lyric_states and all(v == "无资源" for v in lyric_states)
            else "未完全验证"
        ] += 1
        any_candidate = False
        for row in compare(values):
            field, cells = row["field"], row["cells"]
            common = all(s in cells for s in cmd.sources)
            pair = "不适用" if field == "lyrics" else _pair(cells, "search3", "getSong")
            candidate = False
            conflict = False
            if common and cells:
                eligible[field] += 1
                for src, val in cells.items():
                    c = stats[field][src]
                    c["已验证"] += 1
                    c[quality(field, val)] += 1
                    c["首次差异"] += int(src in row["first"])
                if (
                    "search3" in cells
                    and "getSong" in cells
                    and any(
                        quality(field, cells[s]) in ("零值", "无效")
                        for s in ("search3", "getSong")
                    )
                ):
                    pair = "异常数值"
                pairs[field][pair] += 1
                origin, target = cells.get("原曲"), cells.get("getSong")
                candidate = rules.safe_candidate(field, origin, target) and (
                    field != "coverArt" or res.get("内嵌封面") == "可用"
                )
                if field in rules.FIELDS:
                    layer = comparisons.assessment(field, origin, target)["layer"]
                    conflict = bool(layer)
                    if layer:
                        layers[layer] += 1
                        pairs[field][layer] += 1
                candidates += int(candidate)
                conflicts += int(conflict)
                any_candidate |= candidate
                pairs[field]["可补全"] += int(candidate)
                pairs[field]["原曲冲突"] += int(conflict)
            if cmd.name == field and (
                not cmd.source
                or cmd.source == "可补全"
                and candidate
                or cmd.source == "冲突"
                and conflict
                or cmd.source == "接口差异"
                and pair not in ("一致", "双方缺失", "不适用", "无法比较")
                or cmd.source == "未验证"
                and (not common or pair == "无法比较")
                or cmd.source == "异常"
                and errors
            ):
                details.append(
                    {
                        "sid": sid,
                        "title": values.get("getSong", {}).get("title", ""),
                        "cells": cells,
                        "first": row["first"],
                        "pair": pair if common else "排除",
                        "candidate": candidate,
                        "conflict": conflict,
                        "errors": errors,
                        "state": state,
                        "stamp": stamp,
                        "resources": res,
                        "validity": {k: quality(field, v) for k, v in cells.items()},
                    }
                )
        tracks += int(any_candidate)
    return {
        "total": total,
        "eligible": eligible,
        "excluded": excluded,
        "stats": stats,
        "pairs": pairs,
        "assets": assets,
        "lyrics": lyrics,
        "candidates": candidates,
        "tracks": tracks,
        "layers": layers,
        "conflicts": conflicts,
        "details": details[cmd.page * 40 : cmd.page * 40 + 40],
        "count": len(details),
    }


def albums(db, cmd):
    """仅允许同分区同名候选的逐曲确认，拒绝覆盖可靠 ID。"""
    rows = db.execute(
        """SELECT t.id,t.sid,t.summary,c.album FROM tracks t JOIN credits c ON t.id=c.track
    WHERE t.scope=? AND t.review=0 AND c.role='artist' AND c.album IS NOT NULL""",
        (cmd.scope,),
    ).fetchall()
    groups = defaultdict(dict)
    for r in rows:
        v = json.loads(r["summary"])
        groups[v.get("album")][r["album"]] = dict(sid=r["sid"], **v)
    decisions = defaultdict(list)
    for track, target, accepted in db.execute(
        """SELECT d.track,d.target,d.accepted FROM decisions d
         JOIN tracks t ON d.track=t.id WHERE t.scope=? AND t.review=0""",
        (cmd.scope,),
    ):
        decisions[track].append((target, accepted))
    result = []
    for r in rows:
        v = json.loads(r["summary"])
        if v.get("albumId") or not v.get("album"):
            continue
        choices = {a: t for a, t in groups[v["album"]].items() if a != r["album"]}
        for a, accepted in decisions[r["id"]]:
            if accepted and a == r["album"]:
                choices.clear()
                break
            if not accepted:
                choices.pop(a, None)
        if cmd.action == "decide" and cmd.tid == r["id"] and cmd.name in choices:
            if cmd.accept:
                db.execute(
                    "DELETE FROM decisions WHERE track=? AND accepted=1", (cmd.tid,)
                )
                db.execute(
                    "UPDATE credits SET album=? WHERE track=?", (cmd.name, cmd.tid)
                )
            db.execute(
                "INSERT OR REPLACE INTO decisions VALUES(?,?,?)",
                (cmd.tid, cmd.name, int(cmd.accept)),
            )
            return {"ok": True}
        if choices and cmd.action == "albums":
            result.append(
                {"id": r["id"], "sid": r["sid"], "summary": v, "choices": choices}
            )
    if cmd.action == "decide":
        raise Failure(409, "invalid_input")
    return {"total": len(result), "items": result[cmd.page * 20 : cmd.page * 20 + 20]}
