"""读取 v8 已有候选，创建独立重评批次。预览不写入、不触网。"""

import json
import time
from collections import Counter, defaultdict

from . import (
    album_match,
    batch_store,
    diagnosis,
    domestic,
    enrichment,
    evidence,
    field_policy,
    fill_stats,
    matching,
    providers,
    rescore,
    series,
)
from .fill import ITEMS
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
        "source_rate": "请求限流",
        "source_unavailable": "服务暂时不可用",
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
    manual = json.loads(batch_store._job(db, cmd.scope, cmd.batch)["options"]).get(
        "groupReview", False
    )
    result = _summary()
    result["manual"] = manual
    events = defaultdict(set)
    proof = defaultdict(list)
    for tid, k, value, source in db.execute(
        """SELECT e.track,e.field,e.value,case when e.field='coverArt' then coalesce(json_extract(e.evidence,'$.coverSource'),json_extract(e.evidence,'$.source')) else json_extract(e.evidence,'$.source') end FROM batch_events b JOIN online_events e ON e.id=b.event WHERE b.batch=?""",
        (cmd.batch,),
    ):
        events[tid].add(k)
        proof[tid].append(
            dict(
                field=k,
                source=source or "",
                value=value if k not in rescore.RESOURCE else "已校验",
            )
        )
    sources = Counter()
    evidence = Counter()
    stats = Counter()
    contributions = Counter()
    for values in proof.values():
        contributions.update(
            v["source"]
            if v["source"] in providers.SOURCES or v["source"] == "library"
            else "unknown"
            for v in values
        )
    unresolved = Counter()
    by_queue = defaultdict(Counter)
    routes = Counter()
    effective = _summary()
    samples = []
    for (
        tid,
        fields,
        state,
        reason,
        route,
        network,
        title,
        candidates,
        remaining,
        retry,
    ) in db.execute(
        ITEMS
        + "SELECT i.track,i.fields,i.state,i.reason,i.route,m.network,i.title,i.candidates,i.remaining,d.retry FROM live i LEFT JOIN fill_metrics m USING(batch,track) LEFT JOIN fill_diagnostics d USING(batch,track) WHERE i.batch=? ORDER BY i.track",
        (cmd.batch,),
    ):
        if state in ("待执行", "已取消"):
            continue
        if state != "跳过":
            gaps = set(json.loads(fields)).intersection(matching.FIELDS) - events[tid]
            if gaps:
                unresolved["+".join(sorted(gaps))] += 1
            if route in (
                "待复核",
                "等待重试",
                "重试已结束",
                "待补查",
                "来源不可用",
                "无匹配",
            ):
                active = (
                    gaps
                    if remaining is None
                    else set(json.loads(remaining)).intersection(matching.FIELDS)
                )
                if route in ("等待重试", "重试已结束") and retry:
                    active &= diagnosis.supported(json.loads(retry))
                by_queue[route].update(active)
            saved = json.loads(candidates)
            sources.update(
                {r["source"] for r in saved if r.get("source") in providers.SOURCES}
            )
            evidence.update(
                {
                    k
                    for k in json.loads(fields)
                    if k in matching.FIELDS and any(r.get(k) for r in saved)
                }
            )
        routes[route] += 1
        _count(result, json.loads(fields), events[tid])
        if state == "跳过":
            stats["跳过"] += 1
        else:
            stats[
                "旧版未记录" if network is None else "实际联网" if network else "未联网"
            ] += 1
            stats["请求次数"] += network or 0
            _count(effective, json.loads(fields), events[tid])
        if events[tid] and len(samples) < 30:
            samples.append(dict(title=title, values=proof[tid]))
        if state in ("失败", "待复核", "跳过"):
            for problem in set(explain(reason).split("；")):
                if problem.startswith("已补 "):
                    continue
                result["reasons"][problem or "原批次未记录具体原因"] += 1
    from .workspace import sync

    sync(db, cmd.scope)
    result.update(
        performance=fill_stats.aggregate(db, cmd.batch),
        contributions=contributions,
        outstanding=unresolved,
        queueFields=by_queue,
        completeness=field_policy.completeness(db, cmd.scope, cmd.batch),
        diagnostics=diagnosis.summarize(db, cmd.batch),
        sources=sources,
        evidence=evidence,
        activity=stats,
        routes=routes,
        effective=effective,
        samples=samples,
    )
    result["policy"] = field_policy.describe(result["completeness"]["levels"])
    if cmd.action == "statistics":
        return fill_stats.export(result, cmd.batch)
    return result


def plan(db, cmd, *, retry=None):
    """复用父批次中的未决记录。精确绑定账号、原候选、当前版本、字段和联网许可。"""
    parent = batch_store._job(db, cmd.scope, cmd.batch)
    if (
        parent["state"] not in ("完成", "已取消")
        or not cmd.fields
        or not set(cmd.fields) <= set(matching.FIELDS)
    ):
        raise Failure(409, "selection_changed")
    opts = json.loads(parent["options"])
    levels = (
        field_policy.validate(opts.get("levels", field_policy.LEVELS))
        if retry
        else field_policy.current(db, cmd.scope)
    )
    excluded = field_policy.ignored({"levels": levels})
    ids = series.family(db, cmd.scope, cmd.batch) if cmd.joint else [cmd.batch]
    if cmd.joint:
        permitted = set(opts["sources"])
        for (raw,) in db.execute(
            "SELECT options FROM batches WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(ids),),
        ):
            permitted.intersection_update(json.loads(raw).get("sources", []))
        opts["sources"] = sorted(permitted)
    enabled = []
    if cmd.resources and (set(cmd.fields) - excluded) & rescore.RESOURCE:
        enabled = sorted(
            s
            for (s,) in db.execute("SELECT source FROM online_sources WHERE enabled=1")
            if s in domestic.SOURCES and s in opts["sources"]
        )
        if not enabled:
            raise Failure(409, "source_disabled")
    search = (
        sorted(
            s
            for (s,) in db.execute("SELECT source FROM online_sources WHERE enabled=1")
            if s in opts["sources"]
        )
        if cmd.search
        else []
    )
    if cmd.search and not set(search) - {"caa"}:
        raise Failure(409, "source_disabled")
    opt = {
        "levels": levels,
        "mode": cmd.mode,
        "joint": cmd.joint,
        "albumSearch": cmd.album_search and cmd.search,
        "search": search,
        "sources": opts["sources"],
        "parent": cmd.batch,
        "details": enabled,
        "auto": True,
        "fields": sorted(set(cmd.fields)),
        "delay": (opts["delay"] or 2) if enabled or search else 0,
    }
    opt["multiAlbums"] = field_policy.multi_albums(db, cmd.scope)
    opt["discRequest"] = bool(
        cmd.search and not retry and opt["fields"] == ["discNumber"]
    )
    opt["reclassify"] = not (search or enabled or retry)
    before = Counter()
    if retry:
        opt.update(search=retry[1], automaticRetry=True, retryOf=cmd.batch)
    result = _summary()
    items = []
    selection = retry[0] if retry else set(cmd.ids)
    skipped = Counter()
    samples = []
    lookups = 0
    marks = []
    forecast = Counter()
    credits = (
        evidence.credits(db, ids)
        if cmd.mode != "strict" and {"year", "albumArtist"}.intersection(opt["fields"])
        else {}
    )
    book = (
        album_match.Book(db, cmd.scope)
        if cmd.mode != "strict" or "coverArt" in opt["fields"]
        else None
    )
    parents = []
    for i in series.pending(db, cmd.scope, ids):
        if selection and i["sid"] not in selection:
            continue
        if i["review"]:
            skipped["身份待核验"] += 1
            continue
        snap = enrichment.snapshot(db, cmd.scope, i["sid"])
        if snap["version"] != i["version"]:
            skipped["记录已变化"] += 1
            continue
        ignored = batch_store.ignored_fields(db, i["track"], snap["version"])
        targets = _remaining(
            snap,
            [
                k
                for k in json.loads(i["remaining"] or i["fields"])
                if k in opt["fields"] and k not in ignored
            ],
        )
        if not targets:
            skipped["无可补缺项或已保护"] += 1
            continue
        targets = [k for k in targets if k not in excluded]
        local = snap["local"]
        if retry and not (
            set(targets) - field_policy.passive(local, opt)
        ) & diagnosis.supported(retry[1]):
            continue
        before[i["route"]] += 1
        candidates = evidence.apply(json.loads(i["candidates"]), credits)
        encoded = (
            json.dumps(candidates, ensure_ascii=False) if credits else i["candidates"]
        )
        rows = rescore.rank(local, candidates)
        reuse = book.select(snap, targets, strict=cmd.mode == "strict") if book else {}
        accepted, reasons = rescore.decide(
            local, rows, [k for k in targets if k not in reuse], cmd.mode
        )
        accepted.update(reuse)
        reasons = field_policy.unresolved(local, opt, reasons)
        extra = (
            set(json.loads(i["remaining"] or i["fields"]))
            - set(targets)
            - ignored
            - field_policy.passive(local, opt)
        )
        forecast[
            "待复核"
            if extra
            else "成功"
            if not reasons
            else rescore.route(rows, reasons, {}, True)
            if cmd.mode != "strict" or opt["reclassify"]
            else "待复核"
        ] += 1
        _count(result, targets, accepted)
        if not targets and not extra:
            result["ignoredOnly"] = result.get("ignoredOnly", 0) + 1
        if set(targets) - accepted.keys() and not reasons and not extra:
            result["optionalOnly"] = result.get("optionalOnly", 0) + 1
        result["reasons"].update(set(reasons.values()))
        for k, reason in reasons.items():
            result["fields"][k][
                "无值"
                if reason in ("无候选", "无字段候选", "资源正文未缓存")
                else "复核"
            ] += 1
        if (
            search and set(reasons) - field_policy.passive(local, opt)
        ) or rescore.detail_target(
            local,
            rows,
            set(targets) - set(accepted) - field_policy.passive(local, opt),
            enabled,
        ):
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
        parents.append((i["track"], i["batch"]))
        signature = digest(
            i["batch"], i["track"], snap["version"], targets, encoded, reuse
        )
        marks.append(signature)
        items.append(
            (
                i["track"],
                snap["version"],
                signature,
                json.dumps(targets),
                i["title"],
                encoded,
            )
        )
    token = digest(cmd.scope, opt, sorted(selection), marks)
    if cmd.action == "rescore_preview":
        return dict(
            result,
            token=token,
            pending=len(items),
            policy=field_policy.describe(levels),
            skipped=skipped,
            lookups=lookups,
            forecast=forecast,
            before=before,
            samples=samples,
        )
    if retry and not items:
        return None
    if not items or (not retry and cmd.token != token):
        raise Failure(409, "selection_changed")
    bid = db.execute(
        "INSERT INTO batches(scope,state,stamp,options) VALUES(?,'运行中',?,?)",
        (cmd.scope, int(time.time()), json.dumps(opt)),
    ).lastrowid
    db.executemany(
        """INSERT INTO batch_items(batch,track,state,version,signature,fields,title,candidates)
        VALUES(?,?,'待执行',?,?,?,?,?)""",
        ((bid, *item) for item in items),
    )
    if cmd.joint:
        db.executemany(
            "INSERT INTO fill_links VALUES(?,?,?)", ((bid, t, p) for t, p in parents)
        )
    db.execute(
        "INSERT OR IGNORE INTO scan_links SELECT scan,? FROM scan_links WHERE batch IN (SELECT value FROM json_each(?))",
        (bid, json.dumps(ids)),
    )
    return bid
