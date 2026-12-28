"""按字段记录未采纳原因，按已授权来源派发一次延迟重试。"""

import json
import time
from collections import Counter, defaultdict

from . import matching, providers
from .fill import ITEMS

MIGRATION = """
BEGIN;
CREATE TABLE IF NOT EXISTS fill_diagnostics(
 batch INTEGER,track INTEGER,problems TEXT,errors TEXT,calls TEXT,retry TEXT,due INTEGER,
 PRIMARY KEY(batch,track),FOREIGN KEY(batch,track) REFERENCES batch_items(batch,track) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS retry_due ON fill_diagnostics(due,batch) WHERE due IS NOT NULL;
PRAGMA user_version=12;
COMMIT;
"""
TRANSIENT = {
    "timeout",
    "source_rate",
    "source_unavailable",
    "source_cooling",
    "upstream_error",
    "worker_failed",
}
NO_RETRY = {"纯音乐", "候选值不一致", "发行版本有分歧", "已有值或受保护"}
ERROR_CODES = TRANSIENT | {
    "source_restricted",
    "invalid_cover",
    "source_credentials",
    "not_found",
    "invalid_keyword",
    "source_disabled",
    "selection_changed",
    "cover_limit",
    "body_limit",
    "lyric_mismatch",
    "worker_limit",
}
PROBLEM_CODES = (
    NO_RETRY
    | {
        "歌手缺少跨平台佐证",
        "专辑缺少跨平台佐证",
        "碟轨缺少跨平台佐证",
        "时长不足且缺少跨平台佐证",
        "版本冲突或录音证据不足",
        "无候选",
        "资源正文未缓存",
        "候选值未通过校验",
        "无字段候选",
        "曲名未对齐",
        "版本标记冲突或不明确",
        "缺少时长证据",
        "歌词时间轴、版本或重复校验未通过",
        "存在纯文本歌词，缺少可采纳的同步歌词",
        "封面获取或图片校验失败",
        "缺少发行标识",
        "暂无歌词",
        "歌词检索失败",
        "歌词整段重复",
        "检索词无效",
        "未能完成字段校验",
        "仅生成候选",
    }
    | {label + "不一致" for label in matching.LABELS.values()}
)
BASIC = {"artist", "album"}
RELEASE = set(matching.FIELDS) - {"lyrics", "coverArt"}
CAPABILITIES = {
    "lrc": BASIC | {"lyrics"},
    "tencent": BASIC,
    "mb": RELEASE,
    "caa": {"coverArt"},
    "kugou": set(matching.FIELDS) - {"track", "discNumber"},
    "netease": set(matching.FIELDS),
    "qq": set(matching.FIELDS),
}


def supported(sources):
    """列出本次授权来源能补查的字段，封面归档必须配合发行检索。"""
    return set().union(
        *(CAPABILITIES.get(s, set()) for s in sources if s != "caa" or "mb" in sources)
    )


def relevant(errors, reasons, sources):
    """仅当失败来源能够补充未决字段时，才让该来源影响分流。"""
    gaps = {k for k, v in reasons.items() if v not in NO_RETRY}
    return {
        src: code
        for src, code in errors.items()
        if gaps
        & (
            CAPABILITIES.get(src, set())
            | ({"coverArt"} if src == "mb" and "caa" in sources else set())
        )
    }


def record(db, item, opt, route):
    """只保存受控原因、调用计数和来源代码，禁止离线重评转为后台联网。"""
    errors = {
        s: c if c in ERROR_CODES else "other"
        for s, c in item.get("errors", {}).items()
        if s in providers.SOURCES
    }
    allowed = set(opt.get("search", []) if opt.get("parent") else opt["sources"])
    retry = set(item.get("retry", [])) & allowed
    if "caa" in retry and "mb" in allowed:
        retry.add("mb")
    if "mb" in retry and "caa" in allowed and "coverArt" in item.get("problems", {}):
        retry.add("caa")
    schedule = (
        route == "等待重试"
        and opt["auto"]
        and not opt.get("automaticRetry")
        and retry - {"caa"}
    )
    due = None
    if schedule:
        until = db.execute(
            "SELECT max(until) FROM source_health WHERE source IN (SELECT value FROM json_each(?))",
            (json.dumps(sorted(retry)),),
        ).fetchone()[0]
        due = max(int(time.time()) + 300, until or 0)
    db.execute(
        "INSERT OR REPLACE INTO fill_diagnostics VALUES(?,?,?,?,?,?,?)",
        (
            item["batch"],
            item["track"],
            json.dumps(item.get("problems", {})),
            json.dumps(errors),
            json.dumps(Counter(item.get("network", []))),
            json.dumps(sorted(retry)),
            due,
        ),
    )


def summarize(db, bid):
    """按曲统计错误与字段原因，仅从旧批次提取已知错误代码。"""
    fields = defaultdict(Counter)
    errors = defaultdict(Counter)
    calls = Counter()
    pending = legacy = 0
    for problems, raw, network, due, reason, route in db.execute(
        ITEMS
        + """
        SELECT d.problems,d.errors,d.calls,d.due,i.reason,i.route FROM live i LEFT JOIN fill_diagnostics d USING(batch,track)
        WHERE i.batch=? AND i.state NOT IN ('待执行','已取消','跳过')""",
        (bid,),
    ):
        if raw is None:
            legacy += 1
            for part in set((reason or "").split("；")):
                src, _, code = part.partition(" · ")
                if src in providers.SOURCES and code in TRANSIENT | {
                    "source_restricted",
                    "source_disabled",
                    "not_found",
                    "source_credentials",
                }:
                    errors[src][code] += 1
            continue
        for k, v in json.loads(problems).items():
            if k in matching.FIELDS:
                fields[k][v if v in PROBLEM_CODES else "其他原因"] += 1
        for src, code in json.loads(raw).items():
            if src in providers.SOURCES:
                errors[src][code if code in ERROR_CODES else "other"] += 1
        calls.update(
            {
                k: n
                for k, n in json.loads(network).items()
                if k in providers.SOURCES and type(n) is int
            }
        )
        pending += int(due is not None and route == "等待重试")
    return dict(
        fieldReasons=fields,
        sourceErrors=errors,
        sourceCalls=calls,
        scheduled=pending,
        legacy=legacy,
    )


def claim(db, enabled):
    """以父批次和失败来源分组领取，已撤销、已转交、停用及过期的曲目不会联网。"""
    from . import replay
    from .batch import BatchRequest

    now = int(time.time())
    row = db.execute(
        """SELECT d.batch,d.retry,b.scope,b.options FROM fill_diagnostics d JOIN batches b ON b.id=d.batch
        WHERE d.due<=? AND b.ended+300<=? AND b.state='完成'
        AND NOT EXISTS(SELECT 1 FROM source_health h JOIN json_each(d.retry) j ON h.source=j.value WHERE h.until>?) ORDER BY d.due LIMIT 1""",
        (now, now, now),
    ).fetchone()
    if not row:
        return None
    bid, raw, scope, options = row
    sources = set(json.loads(raw))
    if not sources <= enabled:
        db.execute(
            "UPDATE fill_diagnostics SET due=NULL WHERE batch=? AND retry=?", (bid, raw)
        )
        return None
    ids = [
        sid
        for (sid,) in db.execute(
            ITEMS
            + """
        SELECT t.sid FROM live i JOIN tracks t ON t.id=i.track JOIN fill_diagnostics d ON d.batch=i.batch AND d.track=i.track
        WHERE i.batch=? AND d.retry=? AND d.due<=? AND i.route='等待重试' AND t.scope=?""",
            (bid, raw, now, scope),
        )
    ]
    db.execute(
        "UPDATE fill_diagnostics SET due=NULL WHERE batch=? AND retry=? AND due<=?",
        (bid, raw, now),
    )
    if not ids:
        return None
    opt = json.loads(options)
    child = replay.plan(
        db,
        BatchRequest(
            action="rescore_start",
            scope=scope,
            batch=bid,
            mode=opt["mode"],
            fields=opt["fields"],
            album_search=opt.get("albumSearch", False),
            search=True,
        ),
        retry=(set(ids), sorted(sources)),
    )
    return (scope, child) if child else None


def field_reasons(rows, reasons):
    """只输出预定义的字段分类，避免将曲名、标识、歌词或异常文本带入导出。"""
    result = dict(reasons)
    for field, problem in reasons.items():
        if (
            field == "lyrics"
            and any(r.get("blocked", {}).get(field) == "歌词整段重复" for r in rows)
            and problem == "候选值未通过校验"
        ):
            result[field] = "歌词整段重复"
        elif problem == "版本冲突或录音证据不足" and rows:
            top = rows[0]
            points = top["points"]
            if not points["曲名"]:
                result[field] = "曲名未对齐"
            elif not points["版本"] or top.get("edition"):
                result[field] = "版本标记冲突或不明确"
            elif any(c.endswith("不一致") for c in top["conflicts"]):
                result[field] = next(
                    (
                        label + "不一致"
                        for label in matching.LABELS.values()
                        if label + "不一致" in top["conflicts"]
                    ),
                    problem,
                )
            elif not points["时长"]:
                result[field] = "缺少时长证据"
        elif problem in ("候选值未通过校验", "无字段候选", "资源正文未缓存"):
            if field == "lyrics" and any(r.get("blocked", {}).get(field) for r in rows):
                result[field] = "歌词时间轴、版本或重复校验未通过"
            elif field == "lyrics" and any(
                r.get("lyrics") and not r.get("synced") for r in rows
            ):
                result[field] = "存在纯文本歌词，缺少可采纳的同步歌词"
            elif field == "coverArt" and any(r.get("coverError") for r in rows):
                result[field] = "封面获取或图片校验失败"
            elif (
                field in RELEASE - BASIC
                and any(r.get(field) for r in rows)
                and not any(r.get(field) and r.get("release") for r in rows)
            ):
                result[field] = "缺少发行标识"
    return result
