"""固定验证样本、采集证据和人工判断分别保存。离线回放不依赖服务端状态。"""

import json
import re
from collections import Counter, defaultdict
from typing import Literal

from pydantic import Field

from . import (
    album_match,
    batch_store,
    enrichment,
    evidence,
    identifiers,
    matching,
    rescore,
)
from .settings import Failure, Model
from .storage import digest

MIGRATION = """
BEGIN;
CREATE TABLE IF NOT EXISTS trials(id INTEGER PRIMARY KEY,scope TEXT,batch INTEGER REFERENCES batches,state TEXT,stamp INTEGER,options TEXT);
CREATE TABLE IF NOT EXISTS trial_items(trial INTEGER REFERENCES trials,track INTEGER REFERENCES tracks,sample TEXT,result TEXT,PRIMARY KEY(trial,track));
CREATE TABLE IF NOT EXISTS trial_albums(trial INTEGER REFERENCES trials,album TEXT,songs TEXT,result TEXT,PRIMARY KEY(trial,album));
CREATE TABLE IF NOT EXISTS trial_checks(trial INTEGER,track INTEGER,verdict TEXT,PRIMARY KEY(trial,track),FOREIGN KEY(trial,track) REFERENCES trial_items);
CREATE TABLE IF NOT EXISTS recognition_cache(key TEXT PRIMARY KEY,expires INTEGER,result TEXT);
PRAGMA user_version=14;
COMMIT;
"""


class Request(Model):
    """所有联网操作均需单独声明，回放和导出不接收外部地址。"""

    action: Literal[
        "status",
        "save",
        "enable",
        "disable",
        "disconnect",
        "check",
        "link",
        "list",
        "create",
        "start",
        "resume",
        "cancel",
        "view",
        "report",
        "package",
        "judge",
        "progress",
    ]
    scope: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")
    batch: int = Field(default=0, ge=0)
    trial: int = Field(default=0, ge=0)
    count: int = Field(default=50, ge=50, le=100)
    selected: list[int] = Field(default_factory=list, max_length=100)
    albums: bool = False
    ids: bool = False
    fingerprint: bool = False
    consent: bool = False
    seconds: int = Field(default=120, ge=15, le=120)
    mib: int = Field(default=32, ge=1, le=32)
    track: int = 0
    verdict: Literal["正确", "错误", "未核对"] = "未核对"
    version: str = Field(default="", max_length=64)
    app_key: str = Field(default="", pattern=r"^[!-~]{0,256}$", repr=False)
    user_key: str = Field(default="", pattern=r"^[!-~]{0,256}$", repr=False)


def _reason(local, rows):
    if not rows:
        return "无候选"
    best = rescore.rank(local, rows)
    if not best:
        return "缺少元数据"
    for key in ("版本", "曲名", "歌手", "专辑", "时长"):
        if not best[0]["points"].get(key):
            return key
    return "字段缺失"


def freeze(db, cmd):
    """按冲突类别轮流抽样，保留当时缺项、文件身份和旧算法输入。"""
    if batch_store._job(db, cmd.scope, cmd.batch)["state"] not in ("完成", "已取消"):
        raise Failure(409, "busy")
    pools = defaultdict(list)
    book = album_match.Book(db, cmd.scope)
    credits = evidence.credits(db, [cmd.batch])
    seen = set()
    for row in db.execute(
        """SELECT i.*,t.identity,t.sid FROM batch_items i JOIN tracks t ON t.id=i.track
        WHERE t.scope=? AND i.batch=? AND t.review=0 ORDER BY i.track""",
        (cmd.scope, cmd.batch),
    ):
        tid = row["track"]
        identity = row["identity"]
        if identity and identity in seen:
            continue
        snap = enrichment.snapshot(db, cmd.scope, row["sid"])
        local = snap["local"]
        skip = (
            set(batch_store.ignored_fields(db, tid, snap["version"]))
            | set(snap["locked"])
            | set(local["manual"])
        )
        targets = [
            k
            for k in json.loads(row["fields"])
            if k in matching.FIELDS
            and k in local["missing"]
            and k not in skip
            and not local.get(k)
        ]
        if not targets:
            continue
        seen.add(identity)
        rows = evidence.apply(json.loads(row["candidates"] or "[]"), credits)
        reason = _reason(local, rows)
        sources = {
            s: identifiers.extract(json.loads(v))
            for s, v in db.execute(
                "SELECT source,value FROM observations WHERE track=? AND verified=1 AND source IN ('原曲','getSong','search3')",
                (tid,),
            )
        }
        pools[reason].append(
            dict(
                track=tid,
                identity=identity,
                sid=row["sid"],
                local=local,
                targets=targets,
                old=rows,
                reason=reason,
                ids={s: v for s, v in sources.items() if v},
                reuse=book.select(snap, targets),
                album=book.track.get(tid),
            )
        )
    if not pools:
        raise Failure(409, "no_samples")
    trial = db.execute(
        "INSERT INTO trials(scope,batch,state,stamp,options) VALUES(?,?,'已固定',unixepoch(),'{}')",
        (cmd.scope, cmd.batch),
    ).lastrowid
    for pool in pools.values():
        pool.sort(key=lambda x: digest(cmd.batch, x["track"]))
    n = 0
    while n < cmd.count and any(pools.values()):
        for pool in pools.values():
            if not pool or n >= cmd.count:
                continue
            sample = pool.pop()
            group = sample["album"]
            if group:
                db.execute(
                    "INSERT OR IGNORE INTO trial_albums VALUES(?,?,?,NULL)",
                    (trial, group, json.dumps(book.groups[group])),
                )
            db.execute(
                "INSERT INTO trial_items VALUES(?,?,?,NULL)",
                (trial, sample["track"], json.dumps(sample)),
            )
            n += 1
    return trial


def _value(k, v):
    if k in rescore.RESOURCE:
        return digest(v)[:12] if v else ""
    return v


def _brief(row, local, rank):
    return dict(
        rank=rank,
        source=row["source"],
        score=row["score"],
        albumScore=row.get("albumScore"),
        aligned=row.get("orderAligned", False),
        similarity=row.get("similarity"),
        id=row["id"],
        release=row.get("release"),
        group=row.get("releaseGroup"),
        isrcs=row.get("isrcs"),
        conflicts=row["conflicts"],
        blocked=row["blocked"],
        values={
            k: _value(k, row[k])
            for k in ("title", "duration", *matching.FIELDS)
            if row.get(k) and row[k] != local.get(k) and k not in ("lyrics", "coverArt")
        },
    )


def album_evidence(songs, record):
    """用相同的发行明细分别运行新旧专辑匹配。"""
    old, new = defaultdict(list), defaultdict(list)
    log = list(record.get("log", []))
    for items in record.get("items", []):
        notes = {"source": items[0]["source"], "release": items[0]["id"]}
        for dest, legacy in ((old, True), (new, False)):
            for t, r in album_match.compare(
                songs, items, legacy=legacy, diagnostics=None if legacy else notes
            ).items():
                dest[t].append(r)
        log.append(notes)
    return old, new, log


def evaluate(sample, result, album):
    """四次纯函数评估。未确定的发行版只展示，不参与发行字段决策。"""
    local = sample["local"]
    tid = str(sample["track"])
    old, new, log = album
    base = sample["old"]
    if result.get("status") == "未选中":
        old, new, log = defaultdict(list), defaultdict(list), []
    ids = result.get("byId", [])
    fp = result.get("byPrint", [])
    stages = []
    previous = {}
    for index, extra in enumerate(
        (old[tid], new[tid], new[tid] + ids, new[tid] + ids + fp)
    ):
        rows = rescore.rank(local, base + extra, legacy=index == 0)
        eligible = [r for r in rows if not r.get("rejected")]
        reuse = sample["reuse"]
        chosen, reasons = rescore.decide(
            local, eligible, [k for k in sample["targets"] if k not in reuse], "smart"
        )
        chosen.update(reuse)
        values = {k: _value(k, r[k]) for k, r in chosen.items()}
        changed = [k for k in previous if k in values and previous[k] != values[k]]
        conflicts = [k for k, v in reasons.items() if "不一致" in v or "冲突" in v]
        stages.append(
            dict(
                values=values,
                sources={k: r["source"] for k, r in chosen.items()},
                reasons=reasons,
                added=sorted(values.keys() - previous.keys()),
                lost=sorted(previous.keys() - values.keys()),
                conflicts=sorted(set(changed + conflicts)),
            )
        )
        previous = values
    ranking = []
    for rank, r in enumerate(rows, 1):
        brief = _brief(r, local, rank)
        brief["origin"] = (
            "指纹"
            if r.get("via") == "print"
            else "已有标识"
            if r.get("via") == "id"
            else "专辑检索"
            if r.get("albumScore")
            else "原候选"
        )
        if r.get("rejected"):
            brief["conflicts"] = brief["conflicts"] + [r["rejected"]]
        ranking.append(brief)
    gained = sorted(previous.keys() - stages[0]["values"].keys())
    return dict(
        track=sample["track"],
        reason=sample["reason"],
        targets=sample["targets"],
        local={
            k: _value(k, v)
            for k, v in local.items()
            if k in ("title", "duration", *matching.FIELDS)
        },
        ids=result.get("ids", sample["ids"]),
        albums=log or [{"status": "未查询"}],
        stages=stages,
        ranking=ranking,
        gained=gained,
        metrics=result.get("metrics", {}),
        status=result.get("status", "未查询"),
    )


def replay(samples, albums, checks=None):
    """从本地证据包重算全部指标；分母为零保持未验证。"""
    groups = {k: album_evidence(**v) for k, v in albums.items()}
    data = []
    stats = Counter()
    steps = [Counter() for _ in range(4)]
    for entry in samples:
        sample = entry["sample"]
        item = evaluate(
            sample,
            entry["result"],
            groups.get(sample["album"], (defaultdict(list), defaultdict(list), [])),
        )
        verdict = (checks or {}).get(sample["track"], "未核对")
        item["verdict"] = verdict
        data.append(item)
        stats.update(item["metrics"])
        stats.update(
            missing=len(item["targets"]),
            gained=len(item["gained"]),
            review=len(item["stages"][-1]["reasons"]),
            checked=int(verdict != "未核对"),
            correct=int(verdict == "正确"),
        )
        for step, stage in zip(steps, item["stages"]):
            step.update(
                {k: len(stage[k]) for k in ("added", "lost", "conflicts", "values")}
            )
    rates = {}
    for label, a, b in (
        ("指纹生成", "generated", "attempts"),
        ("查询命中", "hits", "queries"),
        ("有效录音", "metadata", "queries"),
        ("发行确定", "release", "queries"),
        ("新增可靠候选", "gained", "missing"),
        ("人工准确率", "correct", "checked"),
    ):
        rates[label] = [
            stats[a],
            stats[b],
            round(100 * stats[a] / stats[b], 2) if stats[b] else None,
        ]
    if not any(
        entry["result"] and entry["result"].get("status") != "未选中"
        for entry in samples
    ):
        rates["新增可靠候选"][2] = None
    stats["fingerprintAdded"] = steps[3]["added"]
    stats["identifierAdded"] = steps[2]["added"]
    stats["albumAdded"] = steps[1]["added"]
    report = dict(
        count=len(data),
        writes=0,
        stats=stats,
        rates=rates,
        steps=steps,
        errors=[i + 1 for i, x in enumerate(data) if x["verdict"] == "错误"],
        strata=Counter(x["reason"] for x in data),
    )
    return dict(report=report, items=data)


def job(db, cmd):
    """验证任务归属绑定原分区和批次。"""
    row = db.execute(
        "SELECT * FROM trials WHERE scope=? AND batch=? AND id=?",
        (cmd.scope, cmd.batch, cmd.trial),
    ).fetchone()
    if not row:
        raise Failure(404, "not_found")
    return row


def package(db, cmd):
    """读取证据快照，不返回人工判断、账号、路径、签名和指纹。"""
    samples = []
    for s, r in db.execute(
        "SELECT sample,result FROM trial_items WHERE trial=? ORDER BY track",
        (cmd.trial,),
    ):
        sample = json.loads(s)
        sample.pop("sid", None)
        samples.append(dict(sample=sample, result=json.loads(r or "{}")))
    albums = {
        k: dict(songs=json.loads(s), record=json.loads(r or "{}"))
        for k, s, r in db.execute(
            "SELECT album,songs,result FROM trial_albums WHERE trial=?", (cmd.trial,)
        )
    }
    return dict(samples=samples, albums=albums)


def command(db, cmd):
    """管理端只允许向验证表写入样本和独立人工结论。"""
    if cmd.action == "list":
        return [
            dict(r)
            for r in db.execute(
                "SELECT id,state,stamp FROM trials WHERE scope=? AND batch=? ORDER BY id DESC",
                (cmd.scope, cmd.batch),
            )
        ]
    if cmd.action == "create":
        return dict(trial=freeze(db, cmd))
    row = job(db, cmd)
    if cmd.action == "progress":
        done, total = db.execute(
            "SELECT count(CASE WHEN result IS NOT NULL AND coalesce(json_extract(result,'$.pending'),0)=0 THEN 1 END),count(*) FROM trial_items WHERE trial=?",
            (cmd.trial,),
        ).fetchone()
        return dict(done=done, total=total, state=row["state"])
    if cmd.action == "judge":
        if (
            row["state"] != "完成"
            or not db.execute(
                "SELECT 1 FROM trial_items WHERE trial=? AND track=? AND result IS NOT NULL AND coalesce(json_extract(result,'$.status'),'')!='未选中'",
                (cmd.trial, cmd.track),
            ).fetchone()
        ):
            raise Failure(409, "selection_changed")
        db.execute(
            "INSERT OR REPLACE INTO trial_checks VALUES(?,?,?)",
            (cmd.trial, cmd.track, cmd.verdict),
        )
    bundle = package(db, cmd)
    if cmd.action == "package":
        if not cmd.consent:
            raise Failure(403, "invalid_input")
        return _safe_export(bundle)
    checks = dict(
        db.execute("SELECT track,verdict FROM trial_checks WHERE trial=?", (cmd.trial,))
    )
    result = replay(**bundle, checks=checks)
    if cmd.action == "report":
        return result["report"]
    return dict(result, state=row["state"], trial=cmd.trial)


def _safe_export(value):
    """即使旧候选夹带额外网络字段，也不能进入本地文件。"""
    if isinstance(value, dict):
        return {
            k: _safe_export(v)
            for k, v in value.items()
            if not re.search(
                r"(?i)url|cookie|token|path|password|secret|fingerprint|authorization|apikey|app_key|user_key|directlink|pickcode|^audio$",
                k,
            )
        }
    if isinstance(value, list):
        return [_safe_export(v) for v in value]
    if isinstance(value, str) and re.search(
        r"(?i)://|^(?:[a-z]:[\\/]|/|\\\\)|(?:cookie|token|password|authorization|api_key)=",
        value,
    ):
        return ""
    return value


def main():
    """只读本地 JSON，标准输出仅打印脱敏统计。"""
    import argparse

    parser = argparse.ArgumentParser(description="离线回放验证包")
    parser.add_argument("file")
    args = parser.parse_args()
    try:
        with open(args.file, encoding="utf-8-sig") as stream:
            bundle = json.load(stream)
        print(
            json.dumps(
                replay(bundle["samples"], bundle["albums"])["report"],
                ensure_ascii=False,
                indent=2,
            )
        )
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError):
        parser.error("无法读取回放包或格式不匹配")


if __name__ == "__main__":
    main()
