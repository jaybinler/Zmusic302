"""固定验证样本、采集证据和人工判断分别保存。离线回放不依赖服务端状态。"""

import json
from collections import Counter, defaultdict
from copy import deepcopy
from typing import Literal

from pydantic import Field

from . import (
    album_match,
    batch_store,
    directory_match,
    enrichment,
    evidence,
    identifiers,
    matching,
    recognition,
    rescore,
    rules,
    trial_consensus,
    trial_peers,
    validation_export,
)
from . import validation_evidence as proof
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
        "save_check",
        "enable",
        "disable",
        "disconnect",
        "check",
        "link",
        "list",
        "history",
        "create",
        "start",
        "resume",
        "cancel",
        "view",
        "report",
        "package",
        "analysis",
        "judge",
        "progress",
        "resources",
        "peers",
        "directories",
        "forecast",
    ]
    scope: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")
    batch: int = Field(default=0, ge=0)
    trial: int = Field(default=0, ge=0)
    page: int = Field(default=0, ge=0, le=1000000)
    count: int = Field(default=50, ge=50, le=100)
    selected: list[int] = Field(default_factory=list, max_length=100)
    albums: bool = False
    ids: bool = False
    fingerprint: bool = False
    consent: bool = False
    lookup: bool = False
    resource_source: str = Field(default="", max_length=24)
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
                trackSource=snap["origins"].get("track")
                or (
                    "getSong"
                    if snap["detail"].get("track")
                    else "原曲"
                    if snap["raw"].get("track")
                    else "缺失"
                ),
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
        "INSERT INTO trials(scope,batch,state,stamp,options) VALUES(?,?,'已固定',unixepoch(),?)",
        (
            cmd.scope,
            cmd.batch,
            json.dumps(
                {
                    "frozen": dict(
                        count=cmd.count,
                        method="stratified-round-robin",
                        environment=validation_export.environment(),
                    )
                }
            ),
        ),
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
        if isinstance(v, evidence.ResourceDigest):
            return v[:12]
        return digest(v)[:12] if v else ""
    return v


def _brief(row, local, rank):
    return dict(
        rank=rank,
        source=row["source"],
        score=row["score"],
        points=row["points"],
        albumScore=row.get("albumScore"),
        aligned=row.get("orderAligned", False),
        similarity=row.get("similarity"),
        normalized=row.get("normalized", []),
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


def _continuous_order(songs, items):
    """仅当分碟清单完整、全组一一对应且跨碟有锚点时识别连续轨序。"""
    if len(songs) < 3 or any(not s.get("track") for s in songs.values()):
        return {}
    positions = {}
    for row in items[1:]:
        disc = int(rules.number("discNumber", row.get("discNumber", "")) or 0)
        track = int(rules.number("track", row.get("track", "")) or 0)
        if not disc or not track or (disc, track) in positions:
            return {}
        positions[disc, track] = row
    if len({d for d, t in positions}) < 2:
        return {}
    flattened = [items[0]]
    prev = (0, 0)
    for pos, row in sorted(positions.items()):
        if pos not in ((prev[0], prev[1] + 1), (prev[0] + 1, 1)):
            return {}
        flattened.append(dict(row, track=str(len(flattened))))
        prev = pos
    keys = {
        t: dict(s, title=recognition.album_title(s.get("title", "")))
        for t, s in songs.items()
    }
    hits = album_match.compare(keys, flattened)
    if len(hits) != len(songs) or len({r["discNumber"] for r in hits.values()}) < 2:
        return {}
    return hits


def _album_rows(songs, items, snapshots, notes, *, historical=False):
    # 旧包中的 summary 可能是文件序号。单曲快照优先，无快照的同专歌曲保持原样。
    aligned, weak = dict(songs), set()
    for tid, local in snapshots.items():
        if tid not in songs:
            continue
        if local.get("track"):
            aligned[tid] = dict(songs[tid], track=local["track"])
        elif (
            songs[tid].get("track")
            and "track" not in local.get("manual", [])
            and (historical or proof.valid_snapshot(songs[tid], local))
        ):
            weak.add(tid)
    # 以至少三首其他歌曲确定专辑后，才尝试解释 OT 副题和重复版本词。
    strict = album_match.compare(aligned, items, diagnostics=notes)
    alternate = _continuous_order(aligned, items)
    if alternate:
        notes["trackPolicy"] = "检测到跨碟连续编号，仅用于核对碟号"
        notes["discLayout"] = {t: r["discNumber"] for t, r in alternate.items()}
    if len(strict) >= 3 and len(strict) < len(aligned):
        expanded = {
            t: dict(s, title=recognition.album_title(s.get("title", "")))
            if t not in strict
            else s
            for t, s in aligned.items()
        }
        if expanded != aligned:
            detail = {}
            mapped = album_match.compare(expanded, items, diagnostics=detail)
            if mapped.keys() > strict.keys():
                notes.update(detail)
                for t in mapped.keys() - strict.keys():
                    mapped[t]["albumTitleProof"] = True
                return mapped
    if weak:
        shadow = {t: dict(s) for t, s in aligned.items()}
        # 多个单曲快照同时缺少摘要轨号，才可把未抽样同专轨号作为弱证据重评。
        uncertain = weak | (set(songs) - snapshots.keys() if len(weak) >= 2 else set())
        for t in uncertain:
            shadow[t].pop("track", None)
        # 沿用整专覆盖、版本和时长门槛，重复映射和可信轨号冲突不能用弱轨号绕过。
        trial = {}
        hits = album_match.compare(shadow, items, diagnostics=trial)
        anchors = {t: r for t, r in hits.items() if r.get("track")}
        conflicts = {
            t
            for t in anchors
            if t in uncertain
            and songs[t].get("track")
            and album_match.norm("track", songs[t]["track"])
            != album_match.norm("track", anchors[t]["track"])
        }
        if conflicts:
            notes["weakTracks"] = len(conflicts)
        positions = {
            (
                album_match.norm("discNumber", r.get("discNumber", "1")),
                album_match.norm("track", r["track"]),
            )
            for r in anchors.values()
        }
        if (
            len(anchors) >= 3
            and len(conflicts & weak) >= 2
            and len(positions) == len(anchors) == len(songs)
            and all(d and t and d != "0" and t != "0" for d, t in positions)
            and len(conflicts) >= 0.8 * len(uncertain)
        ):
            notes.update(trial)
            notes["trackPolicy"] = "整专独立对齐，摘要轨号仅供参考"
            return hits
    return strict


def _initial_rows(local, base, album, legacy):
    ordinary = [r for r in album if not r.get("albumTitleProof")]
    rows = rescore.rank(local, base + ordinary, legacy=legacy)
    proof = [r for r in album if r.get("albumTitleProof")]
    if proof:
        key = recognition.album_title(local.get("title", ""))
        for r in rescore.rank(dict(local, title=key), proof):
            r["normalized"] = ["整专曲名"]
            rows.append(r)
    return rows


def album_evidence(songs, record, snapshots=None, *, historical=False):
    """用相同的发行明细分别运行新旧专辑匹配。"""
    old, new = defaultdict(list), defaultdict(list)
    log = list(record.get("log", []))
    for items in record.get("items", []):
        if not items:
            continue
        notes = {"source": items[0]["source"], "release": items[0]["id"]}
        for t, r in album_match.compare(songs, items, legacy=True).items():
            old[t].append(r)
        original = _album_rows(
            songs, items, snapshots or {}, notes, historical=historical
        )
        combined = proof.inspect_album(
            songs, items, snapshots or {}, notes, historical=historical
        )
        for t, r in (combined or original).items():
            new[t].append(r)
        log.append(notes)
    return old, new, log


def evaluate(sample, result, album, *, baseline=False):
    """四次纯函数评估。未确定的发行版只展示，不参与发行字段决策。"""
    local = sample["local"]
    tid = str(sample["track"])
    old, new, log = album
    base = sample["old"]
    if result.get("status") == "未选中":
        old, new, log = defaultdict(list), defaultdict(list), []
    anchors = recognition.unique_ids(result if "ids" in result else sample)
    ids = recognition.classify(local, result.get("byId", []), anchors)
    fp = recognition.classify(local, result.get("byPrint", []), anchors)
    metrics = dict(result.get("metrics", {}))
    status = result.get("status", "未查询")
    diagnostic = recognition.diagnosis(local, fp or ids, sample["targets"])
    # 退避、授权失败及读取超时不能被解释成曲库无命中。
    if not result.get("pending"):
        if fp:
            status = diagnostic["status"]
        elif "byPrint" in result:
            status = (
                "指纹命中但缺少元数据"
                if metrics.get("hits") or status == "缺少元数据"
                else "指纹未命中"
            )
        elif ids and not metrics.get("queries"):
            status = diagnostic["status"]
    if metrics.get("queries"):
        metrics["recording"] = int(
            len({r["id"] for r in fp if r.get("recordingMatched")}) == 1
        )
        metrics["release"] = int(any(not r.get("rejected") for r in fp))
    stages = []
    previous = {}
    for index, extra in enumerate(([], [], ids, ids + fp)):
        if index < 2:
            initial = _initial_rows(
                local, base, (old if index == 0 else new)[tid], index == 0
            )
        # 标识和指纹已按比较键打分。保留原文展示，避免再次按原文评分。
        rows = sorted(initial + extra, key=lambda r: r["score"], reverse=True)
        eligible = [r for r in rows if not r.get("rejected")]
        reuse = sample["reuse"]
        chosen, reasons = rescore.decide(
            local, eligible, [k for k in sample["targets"] if k not in reuse], "smart"
        )
        chosen.update(reuse)
        if index and "discNumber" in chosen and "discNumber" not in reuse:
            positions = {
                rules.number("discNumber", a["discLayout"][tid])
                for a in log
                if tid in a.get("discLayout", {})
            }
            if positions and positions != {
                rules.number("discNumber", chosen["discNumber"]["discNumber"])
            }:
                del chosen["discNumber"]
                reasons["discNumber"] = "分碟与连续编号冲突"
        values = {k: _value(k, r[k]) for k, r in chosen.items()}
        changed = [k for k in previous if k in values and previous[k] != values[k]]
        conflicts = [k for k, v in reasons.items() if "不一致" in v or "冲突" in v]
        if (
            index == 3
            and (fp or ids or "byPrint" in result)
            and not result.get("pending")
            and status != "发行确定"
        ):
            for k, cause in reasons.items():
                if cause in ("版本冲突或录音证据不足", "无候选"):
                    reasons[k] = status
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
    original_values = dict(previous)
    if not baseline and result.get("status") != "未选中" and not result.get("pending"):
        proof.supplement(sample, result, initial, fp, diagnostic, stages[-1], log)
        final = stages[-1]
        earlier = stages[-2]["values"]
        final["added"] = sorted(previous.keys() - earlier.keys())
        final["lost"] = sorted(earlier.keys() - previous.keys())
        final["conflicts"] = sorted(
            (set(final["conflicts"]) - diagnostic["supplement"].keys())
            | {k for k in previous.keys() & earlier.keys() if previous[k] != earlier[k]}
        )
    diagnostic["previous"] = original_values
    diagnostic["hints"] = {
        k: v for k, v in diagnostic["hints"].items() if k not in previous
    }
    if stages[-1]["reasons"].get("discNumber") == "分碟与连续编号冲突":
        diagnostic["hints"].pop("discNumber", None)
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
        metrics=metrics,
        diagnostic=diagnostic,
        status=status,
    )


def _version_metrics(item, stats):
    diag = item["diagnostic"]
    after = item["stages"][-1]["values"]
    old = diag["v416"]
    current = diag["v417"]
    diag["changes417"] = sorted(
        k for k in after.keys() | current.keys() if after.get(k) != current.get(k)
    )
    stats.update(
        added417=len(after.keys() - current.keys()),
        lost417=len(current.keys() - after.keys()),
        changed417=sum(current[k] != after[k] for k in current.keys() & after.keys()),
    )
    diag["changes"] = sorted(
        k for k in after.keys() | old.keys() if after.get(k) != old.get(k)
    )
    stats.update(
        versionAdded=len(after.keys() - old.keys()),
        versionLost=len(old.keys() - after.keys()),
        versionChanged=sum(old[k] != after[k] for k in old.keys() & after.keys()),
        peerAdded=len(diag["peerAdded"]),
        commonAdded=len(diag.get("common", [])),
        offsetAdded=len(diag.get("common", []))
        if "时长补偿佐证" in diag.get("tags", [])
        else 0,
        coverReused=len(diag.get("sharedCover", [])),
    )
    tags = diag.setdefault("tags", [])
    reasons = item["stages"][-1]["reasons"]
    for tag, active in (
        ("本版新增或调整", diag["changes417"]),
        ("同专快照贡献", diag["peerAdded"]),
        ("多发行共有字段", diag.get("common")),
        ("同版封面复用", diag.get("sharedCover")),
        (
            "疑似标签错配",
            "曲名不一致" in reasons.values()
            and any(
                (r.get("similarity") or 0) >= 0.95 and "曲名不一致" in r["conflicts"]
                for r in item["ranking"]
            ),
        ),
    ):
        if active:
            tags.append(tag)
    if not diag["hints"] and "多发行字段一致" in tags:
        tags.remove("多发行字段一致")
    if not reasons.keys() - rescore.RESOURCE and "有候选但证据不足" in tags:
        tags.remove("有候选但证据不足")
    for k in reasons.keys() & rescore.RESOURCE:
        cause = reasons[k]
        reason = (
            cause
            if cause in ("纯音乐", "暂无歌词")
            else "标签待核对"
            if diag.get("labelReview")
            else "可授权补取"
            if k in diag.get("resourcePending", [])
            else "无字段候选"
            if cause == "无字段候选"
            else "资源校验失败"
            if "校验" in cause
            else "发行未确定"
            if item["status"] != "发行确定"
            else "缺少合格平台标识"
        )
        diag.setdefault("resourceReasons", {})[k] = reason


def _protect(entry):
    sample = entry["sample"]
    blocked = set(entry["result"].get("directory", {}).get("blocked", [])) & set(
        sample["targets"]
    )
    if not blocked:
        return entry
    local = sample["local"]
    guarded = dict(local, manual=sorted(set(local["manual"]) | blocked))
    reuse = {k: v for k, v in sample["reuse"].items() if k not in blocked}
    return dict(entry, sample=dict(sample, local=guarded, reuse=reuse))


def _run(samples, albums, checks=None, *, legacy=False):
    """从本地证据包重算全部指标；分母为零保持未验证。"""
    if not legacy:
        samples = [_protect(entry) for entry in samples]
    snapshots = defaultdict(dict)
    for entry in samples:
        s = entry["sample"]
        if entry["result"].get("status") != "未选中":
            snapshots[s["album"]][str(s["track"])] = s["local"]
    groups = {k: album_evidence(**v, snapshots=snapshots[k]) for k, v in albums.items()}
    # 仅历史对照重现旧版对缺轨号快照的宽松处理，绝不参与当前采纳。
    historical = {
        key: album_evidence(**group, snapshots=snapshots[key], historical=True)
        for key, group in albums.items()
        if any(
            t in group["songs"]
            and not s.get("track")
            and not proof.valid_snapshot(group["songs"][t], s)
            for t, s in snapshots[key].items()
        )
    }
    prior = {}
    for key, (old, _, log) in (groups | historical).items():
        if any(row.get("combinedAccepted") for row in log):
            rows = defaultdict(list)
            for release in albums[key]["record"].get("items", []):
                if release:
                    for t, r in _album_rows(
                        albums[key]["songs"],
                        release,
                        snapshots[key],
                        {},
                        historical=True,
                    ).items():
                        rows[t].append(r)
            prior[key] = (old, rows, log)
    enhanced = {}
    supplemental = {}
    active = dict(snapshots)
    stats = Counter()
    for key, group in albums.items():
        merged = trial_peers.merge(group, snapshots[key])
        if merged is not snapshots[key]:
            ev = group["record"]["peerEvidence"]
            active[key] = merged
            if ev.get("version") == 2 and not ev.get("complete"):
                continue
            enriched = {
                t: {
                    **song,
                    **{
                        k: merged[t][k]
                        for k in ("discNumber", "year", "albumArtist")
                        if merged[t].get(k)
                    },
                }
                if t not in snapshots[key]
                else song
                for t, song in group["songs"].items()
            }
            target = supplemental if ev.get("version") == 2 else enhanced
            target[key] = album_evidence(enriched, group["record"], snapshots=merged)
            stats["peerCount"] += len(merged) - len(snapshots[key])
    data = []
    steps = [Counter() for _ in range(4)]
    for entry in samples:
        sample = entry["sample"]
        item = evaluate(
            sample,
            entry["result"],
            groups.get(sample["album"], (defaultdict(list), defaultdict(list), [])),
        )
        comparison = item
        if sample["album"] in historical:
            comparison = evaluate(sample, entry["result"], historical[sample["album"]])
            item["diagnostic"]["previous"] = comparison["diagnostic"]["previous"]
        original = comparison["stages"][-1]["values"].copy()
        if sample["album"] in enhanced:
            baseline = item["diagnostic"]["previous"]
            item = evaluate(sample, entry["result"], enhanced[sample["album"]])
            item["diagnostic"]["previous"] = baseline
        item["diagnostic"]["v416"] = original
        item["diagnostic"]["peerAdded"] = (
            sorted(item["stages"][-1]["values"].keys() - original.keys())
            if sample["album"] in enhanced
            else []
        )
        data.append(item)
    shadows = []
    if supplemental and not legacy:
        for entry, item in zip(samples, data):
            s = entry["sample"]
            key = s["album"]
            shadows.append(
                evaluate(s, entry["result"], supplemental[key])
                if key in supplemental
                else deepcopy(item)
            )
        trial_consensus.common_fields(samples, albums, shadows)
        trial_consensus.covers(samples, shadows)
    trial_consensus.common_fields(samples, albums, data)
    trial_consensus.covers(samples, data)
    for index, (entry, item) in enumerate(zip(samples, data)):
        s = entry["sample"]
        key = s["album"]
        diag = item["diagnostic"]
        original = item["stages"][-1]["values"].copy()
        diag["v417"] = original
        ev = albums.get(key, {}).get("record", {}).get("peerEvidence", {})
        if ev:
            diag["peerReason"] = ev.get("reason", "旧版快照")
            diag["peerMembers"] = ev.get("members", {})
        if key in supplemental and "supplement" in diag:
            shadow = (
                shadows[index]
                if shadows
                else evaluate(s, entry["result"], supplemental[key])
            )
            proposed = shadow["stages"][-1]["values"]
            if not original.items() <= proposed.items():
                diag["peerReason"] = "候选减少或改值，已隔离"
                stats["peerConflict"] += 1
                continue
            for field in sorted(proposed.keys() - original.keys()):
                if field not in rescore.RESOURCE:
                    trial_consensus._add(
                        item,
                        s,
                        field,
                        proposed[field],
                        "同专快照 + 发行曲目表",
                        kind="peerAdded",
                    )
    trial_consensus.common_fields(samples, albums, data, grouped=True)
    directory_reasons = directory_match.apply(
        samples, albums, data, active, stats, legacy=legacy
    )
    peer_summary = trial_peers.diagnostics(albums, stats)
    for entry, item in zip(samples, data):
        sample = entry["sample"]
        verdict = (checks or {}).get(sample["track"], "未核对")
        diag = item["diagnostic"]
        if sample["album"] in prior:
            diag["previous"] = evaluate(
                sample, entry["result"], prior[sample["album"]], baseline=True
            )["stages"][-1]["values"]
        before = diag["previous"]
        after = item["stages"][-1]["values"]
        _version_metrics(item, stats)
        diag["delta"] = {
            "added": sorted(after.keys() - before.keys()),
            "lost": sorted(before.keys() - after.keys()),
            "changed": sorted(
                k for k in after.keys() & before.keys() if before[k] != after[k]
            ),
        }
        stats.update(
            {"delta" + k.title(): len(fields) for k, fields in diag["delta"].items()}
        )
        summary = (
            albums.get(sample["album"], {})
            .get("songs", {})
            .get(str(sample["track"]), {})
        )
        if summary.get("track") and summary["track"] != sample["local"].get("track"):
            item["diagnostic"]["summaryTrack"] = summary["track"]
            item["diagnostic"]["trackSource"] = sample.get(
                "trackSource", "旧包来源未知"
            )
        item["verdict"] = verdict
        stats.update(item["metrics"])
        stats.update(
            missing=len(item["targets"]),
            gained=len(item["gained"]),
            hints=len(item["diagnostic"]["hints"]),
            resourcePending=int(bool(diag.get("resourcePending"))),
            resourceQueries=int(bool(entry["result"].get("resourceProof"))),
            supplement=len(
                diag.get("supplement", {}).keys() & set(item["stages"][-1]["added"])
            ),
            trackDifferences=int("summaryTrack" in item["diagnostic"]),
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
        ("录音确认", "recording", "queries"),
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
    stats["fingerprintAdded"] = steps[3]["added"] - stats["supplement"]
    stats["identifierAdded"] = steps[2]["added"]
    stats["albumAdded"] = steps[1]["added"]
    report = dict(
        algorithm="0.4.18" if legacy else validation_export.ALGORITHM,
        peerSummary=peer_summary,
        directoryReasons=directory_reasons,
        resourceReasons=Counter(
            reason
            for x in data
            for reason in x["diagnostic"].get("resourceReasons", {}).values()
        ),
        tags=Counter(tag for x in data for tag in x["diagnostic"].get("tags", [])),
        fieldReasons=Counter(
            reason for x in data for reason in x["stages"][-1]["reasons"].values()
        ),
        outcomes=Counter(x["status"] for x in data),
        count=len(data),
        writes=0,
        stats=stats,
        rates=rates,
        steps=steps,
        errors=[i + 1 for i, x in enumerate(data) if x["verdict"] == "错误"],
        strata=Counter(x["reason"] for x in data),
    )
    return dict(report=report, items=data)


def _diff(before, after):
    return dict(
        added=sorted(after.keys() - before.keys()),
        lost=sorted(before.keys() - after.keys()),
        changed=sorted(
            k for k in before.keys() & after.keys() if before[k] != after[k]
        ),
    )


def replay(samples, albums, checks=None):
    """按同一冻结输入独立计算四个组合。历史分支只提供对照，不参与候选选择。"""
    samples = validation_export.restore(samples)
    bare = (
        [
            dict(e, result={k: v for k, v in e["result"].items() if k != "directory"})
            for e in samples
        ]
        if any("directory" in e["result"] for e in samples)
        else samples
    )
    plain = (
        {
            key: dict(
                g, record={k: v for k, v in g["record"].items() if k != "peerEvidence"}
            )
            for key, g in albums.items()
        }
        if any("peerEvidence" in g["record"] for g in albums.values())
        else albums
    )
    cache = {}

    def branch(rows, groups, legacy=False):
        if bare is samples and plain is albums:
            legacy = False
        key = (rows is samples, groups is albums, legacy)
        if key not in cache:
            cache[key] = _run(rows, groups, checks, legacy=legacy)
        return cache[key]

    joint = branch(samples, albums)
    report = joint["report"]
    runs = {
        "原始": branch(bare, plain),
        "仅目录": branch(samples, plain),
        "仅同专": branch(bare, albums),
        "联合": joint,
    }

    def fields(run):
        return {
            (i, k): v
            for i, item in enumerate(run["items"])
            for k, v in item["stages"][-1]["values"].items()
        }

    def counts(a, b):
        return {k: len(v) for k, v in _diff(a, b).items()}

    maps = {k: fields(run) for k, run in runs.items()}
    report["combinations"] = {
        k: dict(values=len(m), **counts(maps["原始"], m)) for k, m in maps.items()
    }
    old = branch(samples, albums, True)
    report["delta418"] = counts(fields(old), maps["联合"])
    reference = fields(branch(samples, plain, True))
    report["directory418"] = dict(
        values=len(reference), **counts(reference, maps["联合"])
    )
    for i, item in enumerate(joint["items"]):
        diag = item["diagnostic"]
        tags = diag.setdefault("tags", [])
        if "本版新增或调整" in tags:
            tags.remove("本版新增或调整")
        diag["v418"] = old["items"][i]["stages"][-1]["values"].copy()
        current = item["stages"][-1]["values"]
        diag["changes418"] = sorted(
            k for keys in _diff(diag["v418"], current).values() for k in keys
        )
        if diag["changes418"]:
            tags.append("本版新增或调整")
        differences = {}
        for name in ("仅目录", "仅同专"):
            stage = runs[name]["items"][i]["stages"][-1]
            diff = _diff(stage["values"], current)
            if diff["lost"] or diff["changed"]:
                differences[name] = {
                    k: stage["sources"].get(k, "未知")
                    for k in diff["lost"] + diff["changed"]
                }
        if differences:
            diag["interaction"] = differences
            tags.append("联合减少或改值")
    report["tags"] = Counter(
        tag for item in joint["items"] for tag in item["diagnostic"]["tags"]
    )
    return joint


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


def history(db, cmd):
    """仅返回当前分区的任务索引。打开详情时再读取冻结样本。"""
    if not cmd.scope:
        raise Failure(400, "invalid_input")
    limit = 20
    batches = db.execute(
        """SELECT id, stamp FROM batches WHERE scope=? AND state IN ('完成','已取消')
        ORDER BY id DESC""",
        (cmd.scope,),
    )
    rows = db.execute(
        """SELECT t.id, t.batch, t.state, t.stamp,
            (SELECT count(*) FROM trial_items WHERE trial=t.id) AS count
        FROM trials t JOIN batches b ON b.id=t.batch AND b.scope=t.scope
        WHERE t.scope=? AND (?=0 OR t.batch=?)
        ORDER BY t.id DESC LIMIT ? OFFSET ?""",
        (cmd.scope, cmd.batch, cmd.batch, limit + 1, cmd.page * limit),
    ).fetchall()
    return {
        "batches": [dict(row) for row in batches],
        "tasks": [dict(row) for row in rows[:limit]],
        "more": len(rows) > limit,
    }


def command(db, cmd):
    """管理端只允许向验证表写入样本和独立人工结论。"""
    if cmd.action == "history":
        return history(db, cmd)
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
    if cmd.action == "peers":
        trial_peers.capture(db, cmd, row["state"])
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
    if cmd.action in ("analysis", "package") and not cmd.consent:
        raise Failure(403, "invalid_input")
    bundle = package(db, cmd)
    if cmd.action == "package":
        return validation_export.portable(bundle)
    checks = dict(
        db.execute("SELECT track,verdict FROM trial_checks WHERE trial=?", (cmd.trial,))
    )
    if cmd.action == "analysis":
        return validation_export.analysis(row, bundle, checks, replay)
    result = replay(**bundle, checks=checks)
    if cmd.action == "report":
        return result["report"]
    return dict(result, state=row["state"], trial=cmd.trial)


_safe_export = validation_export.safe_export


def main():
    """只读本地 JSON，默认仅打印脱敏统计。"""
    import argparse

    parser = argparse.ArgumentParser(description="离线回放验证包")
    parser.add_argument("file")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--compare", action="store_true", help="与导出时的结果比较")
    mode.add_argument("--verify", action="store_true", help="复现不一致时返回 1")
    args = parser.parse_args()
    try:
        with open(args.file, encoding="utf-8-sig") as stream:
            bundle = json.load(stream)
        result = validation_export.offline(bundle, replay)
        output = result["report"]
        if args.compare or args.verify:
            if "schemaVersion" not in bundle:
                parser.error("旧回放包没有结果基准，请使用不带选项的回放命令")
            output = validation_export.comparison(bundle, result)
        print(json.dumps(output, ensure_ascii=False, indent=2))
        if args.verify and not output["identical"]:
            raise SystemExit(1)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        OverflowError,
    ):
        parser.error("无法读取回放包或格式不匹配")


if __name__ == "__main__":
    main()
