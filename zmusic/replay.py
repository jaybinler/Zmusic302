"""读取 v8 已有候选，创建独立重评批次。预览不写入、不触网。"""

import json
import time
from collections import Counter, defaultdict

from . import batch_store, domestic, enrichment, matching, providers, rescore
from .settings import Failure
from .storage import digest


def _remaining(snap, fields):
    local = snap["local"]
    return [
        k
        for k in fields
        if k in local["missing"] and not local.get(k) and k not in local["manual"]
    ]


def _summary():
    return {"fields": defaultdict(Counter), "outcomes": Counter(), "reasons": Counter()}


def _count(report, targets, accepted):
    if not targets:
        return
    report["outcomes"][
        "全部补全"
        if len(accepted) == len(targets)
        else "部分补全"
        if accepted
        else "未补全"
    ] += 1
    for k in targets:
        report["fields"][k]["目标"] += 1
        if k in accepted:
            report["fields"][k]["采纳"] += 1


def explain(reason):
    """统一显示旧记录中的来源错误，保留原始数据库记录。"""
    if "；" in reason:
        return "；".join(explain(part) for part in reason.split("；"))
    errors = {
        "source_rate": "限流或暂时不可用",
        "source_restricted": "匿名访问受限",
        "source_disabled": "来源已停用",
        "timeout": "请求超时",
        "upstream_error": "上游异常",
        "worker_failed": "子进程异常",
        "selection_changed": "资料已变化",
        "source_credentials": "授权异常",
        "source_cooling": "暂时退避",
        "invalid_keyword": "检索词无效",
        "not_found": "未找到详情",
    }
    parts = []
    for part in reason.split("、"):
        src, sep, code = part.partition(" · ")
        if sep and src in providers.SOURCES:
            parts.append(providers.SOURCES[src][0] + " · " + errors.get(code, code))
        else:
            parts.append(errors.get(part, part))
    return "、".join(parts)


def report(db, cmd):
    """按批次写入事件而非当前展示值统计，允许在回退后查看历史。"""
    batch_store._job(db, cmd.scope, cmd.batch)
    result = _summary()
    events = defaultdict(set)
    for tid, k in db.execute(
        """SELECT e.track,e.field FROM batch_events b JOIN online_events e ON e.id=b.event WHERE b.batch=?""",
        (cmd.batch,),
    ):
        events[tid].add(k)
    for tid, fields, state, reason in db.execute(
        "SELECT track,fields,state,reason FROM batch_items WHERE batch=?", (cmd.batch,)
    ):
        if state in ("待执行", "已取消"):
            continue
        _count(result, json.loads(fields), events[tid])
        if state in ("失败", "待复核", "跳过"):
            for problem in set(explain(reason).split("；")):
                if problem.startswith("已补 "):
                    continue
                result["reasons"][problem or "原批次未记录具体原因"] += 1
    return result


def plan(db, cmd):
    """复用父批次中的未决记录。精确绑定账号、原候选、当前版本、字段和联网许可。"""
    parent = batch_store._job(db, cmd.scope, cmd.batch)
    if (
        parent["state"] not in ("完成", "已取消")
        or not cmd.fields
        or not set(cmd.fields) <= set(matching.FIELDS)
    ):
        raise Failure(409, "selection_changed")
    opts = json.loads(parent["options"])
    enabled = []
    if cmd.resources and set(cmd.fields) & rescore.RESOURCE:
        enabled = sorted(
            s
            for (s,) in db.execute("SELECT source FROM online_sources WHERE enabled=1")
            if s in domestic.SOURCES and s in opts["sources"]
        )
        if not enabled:
            raise Failure(409, "source_disabled")
    opt = {
        "sources": opts["sources"],
        "parent": cmd.batch,
        "details": enabled,
        "auto": True,
        "fields": sorted(set(cmd.fields)),
        "delay": (opts["delay"] or 2) if enabled else 0,
    }
    result = _summary()
    items = []
    selection = set(cmd.ids)
    skipped = Counter()
    samples = []
    lookups = 0
    marks = []
    for i in db.execute(
        """SELECT i.*,t.sid,t.review FROM batch_items i JOIN tracks t ON t.id=i.track
        WHERE batch=? AND t.scope=? AND i.state='待复核' ORDER BY i.track""",
        (cmd.batch, cmd.scope),
    ):
        if selection and i["sid"] not in selection:
            continue
        if i["review"]:
            skipped["身份待核验"] += 1
            continue
        snap = enrichment.snapshot(db, cmd.scope, i["sid"])
        if snap["version"] != i["version"]:
            skipped["记录已变化"] += 1
            continue
        targets = _remaining(
            snap,
            [
                k
                for k in json.loads(i["remaining"] or i["fields"])
                if k in opt["fields"]
            ],
        )
        if not targets:
            skipped["无可补缺项或已保护"] += 1
            continue
        local = snap["local"]
        rows = rescore.rank(local, json.loads(i["candidates"]))
        accepted, reasons = rescore.decide(local, rows, targets)
        _count(result, targets, accepted)
        result["reasons"].update(set(reasons.values()))
        for k, reason in reasons.items():
            result["fields"][k][
                "无值"
                if reason in ("无候选", "无字段候选", "资源正文未缓存")
                else "复核"
            ] += 1
        if rescore.detail_target(local, rows, set(targets) - set(accepted), enabled):
            lookups += 1
        if accepted and len(samples) < 30:
            samples.append(
                {
                    "title": i["title"],
                    "sid": i["sid"],
                    "values": [
                        {
                            "field": k,
                            "source": r["source"],
                            "value": r.get("lyricType", "同步歌词")
                            if k == "lyrics"
                            else r.get("image", "封面")
                            if k == "coverArt"
                            else r[k],
                        }
                        for k, r in accepted.items()
                    ],
                }
            )
        signature = digest(
            cmd.batch, i["track"], snap["version"], targets, i["candidates"]
        )
        marks.append(signature)
        items.append(
            (
                i["track"],
                snap["version"],
                signature,
                json.dumps(targets),
                i["title"],
                cmd.batch,
                i["track"],
            )
        )
    token = digest(cmd.scope, opt, sorted(selection), marks)
    if cmd.action == "rescore_preview":
        return dict(
            result,
            token=token,
            pending=len(items),
            skipped=skipped,
            lookups=lookups,
            samples=samples,
        )
    if not items or cmd.token != token:
        raise Failure(409, "selection_changed")
    bid = db.execute(
        "INSERT INTO batches(scope,state,stamp,options) VALUES(?,'运行中',?,?)",
        (cmd.scope, int(time.time()), json.dumps(opt)),
    ).lastrowid
    db.executemany(
        """INSERT INTO batch_items(batch,track,state,version,signature,fields,title,candidates)
        SELECT ?,?,'待执行',?,?,?,?,candidates FROM batch_items WHERE batch=? AND track=?""",
        ((bid, *item) for item in items),
    )
    return bid
