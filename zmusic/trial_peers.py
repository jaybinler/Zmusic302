"""为已完成任务一次性冻结同专曲目，不访问外部服务。"""

import json
from collections import Counter

from . import enrichment, validation_evidence
from .settings import Failure
from .storage import digest


def _member(db, cmd, album, song, member, identities):
    tid, sid, identity, frozen, saved = member
    if not identity or identities[identity] != 1:
        return None, "身份缺失或重复"
    snap = enrichment.snapshot(db, cmd.scope, sid)
    local = snap["local"]
    aid = snap["detail"].get("albumId") or song.get("albumId")
    if (
        not aid
        or aid == "0"
        or digest(cmd.scope, aid) != album
        or snap["track"] != tid
        or snap["raw"].get("albumId", aid) != aid
    ):
        return None, "专辑身份冲突"
    if frozen:
        sample = json.loads(frozen)
        if (
            sample["identity"] != identity
            or sample["album"] != album
            or json.loads(saved or "{}").get("status") == "未选中"
            or any(
                local.get(k) != sample["local"].get(k)
                for k in (
                    "title",
                    "artist",
                    "duration",
                    "album",
                    "track",
                    "discNumber",
                    "year",
                    "albumArtist",
                )
            )
            or set(sample["targets"]) & (set(local["manual"]) | set(snap["locked"]))
        ):
            return None, "冻结样本变化或受保护"
        return {}, "原样本"
    # 只读取原始观测。内部补全不能成为独立证据，保留缺失与保护的区别。
    original = {**snap["raw"], **snap["detail"]}
    fields = (
        "title",
        "artist",
        "album",
        "duration",
        "track",
        "discNumber",
        "year",
        "albumArtist",
    )
    blocked = set(local["manual"]) | set(snap["locked"]) | set(snap["origins"])
    if blocked & {"title", "artist", "album", "duration"}:
        return None, "身份字段受保护"
    peer = {k: original[k] for k in fields if original.get(k) and k not in blocked}
    if not validation_evidence.valid_snapshot(song, peer):
        return None, "曲目身份或时长冲突"
    if blocked.intersection(fields):
        peer["manual"] = sorted(blocked.intersection(fields))
        peer["protection"] = {k: _origin(snap, k) for k in peer["manual"]}
    if "track" in blocked or "discNumber" in blocked:
        return peer, "碟轨受保护"
    return peer, "部分字段排除" if peer.get("manual") else "可用"


def _origin(snap, key):
    origin = snap["origins"].get(key, "")
    if key in snap["locked"]:
        return "锁定"
    if origin in ("内部修正", "内部确认"):
        return origin
    if origin.startswith("自动"):
        return "自动补全"
    return "人工" if key in snap["local"]["manual"] else "其他来源"


def capture(db, cmd, state):
    """逐成员保存采集结果。允许重试未完成分组，保留完整冻结证据。"""
    if not cmd.consent:
        raise Failure(403, "invalid_input")
    if state != "完成":
        raise Failure(409, "busy")
    groups = db.execute(
        "SELECT album,songs,result FROM trial_albums WHERE trial=?", (cmd.trial,)
    ).fetchall()
    for album, raw, result in groups:
        record = json.loads(result or "{}")
        prior = record.get("peerEvidence", {})
        if prior and (prior.get("version") == 1 or prior.get("complete")):
            continue
        songs = json.loads(raw)
        evidence = {"version": 2, "songs": {}, "members": {}, "complete": False}
        if not record.get("items"):
            evidence["reason"] = "无在线曲目表"
        elif not 3 <= len(songs) <= 200:
            evidence["reason"] = "分组规模不适用"
        else:
            members = db.execute(
                """SELECT t.id,t.sid,t.identity,i.sample,i.result FROM tracks t
                LEFT JOIN trial_items i ON i.track=t.id AND i.trial=?
                WHERE t.scope=? AND t.review=0 AND t.id IN
                (SELECT CAST(key AS INTEGER) FROM json_each(?))""",
                (cmd.trial, cmd.scope, raw),
            ).fetchall()
            indexed = {str(x[0]): x for x in members}
            counts = Counter(x[2] for x in members)
            for tid, song in songs.items():
                if tid not in indexed:
                    evidence["members"][tid] = "成员不可用"
                    continue
                peer, reason = _member(db, cmd, album, song, indexed[tid], counts)
                evidence["members"][tid] = reason
                if peer:
                    evidence["songs"][tid] = peer
            evidence["complete"] = all(
                v in ("原样本", "可用", "部分字段排除")
                for v in evidence["members"].values()
            )
            evidence["reason"] = "完整" if evidence["complete"] else "部分证据待核对"
        db.execute(
            """UPDATE trial_albums SET result=json_set(coalesce(result,'{}'),'$.peerEvidence',json_set(json(?),'$.stamp',unixepoch()))
                    WHERE trial=? AND album=?""",
            (json.dumps(evidence), cmd.trial, album),
        )


def merge(group, original):
    """合并独立有效记录，不用未采集成员作为支持证据。"""
    evidence = group["record"].get("peerEvidence", {})
    songs = group["songs"]
    peers = evidence.get("songs", {})
    if not peers or not original or evidence.get("version") not in (1, 2):
        return original
    expected = songs.keys() - original.keys()
    if (
        not peers.keys() <= expected
        or evidence["version"] == 1
        and peers.keys() != expected
    ):
        return original
    if any(
        not validation_evidence.valid_snapshot(songs[t], s) for t, s in peers.items()
    ):
        return original
    return {**original, **peers}


def diagnostics(albums, stats):
    """汇总分组与成员状态，导出汇总不包含歌名和路径。"""
    groups = Counter()
    members = Counter()
    excluded = Counter()
    for group in albums.values():
        ev = group["record"].get("peerEvidence", {})
        groups[ev.get("reason", "旧版快照" if ev else "未采集或旧包无记录")] += 1
        members.update(ev.get("members", {}).values())
        stats["peerStored"] += len(ev.get("songs", {}))
        for peer in ev.get("songs", {}).values():
            for key in peer.get("manual", []):
                reason = peer.get("protection", {}).get(key)
                excluded[
                    reason
                    if reason
                    in {"锁定", "内部修正", "内部确认", "自动补全", "人工", "其他来源"}
                    else "旧包未知"
                ] += 1
    return dict(groups=groups, members=members, excluded=excluded)
