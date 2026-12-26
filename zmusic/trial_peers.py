"""为已完成任务一次性冻结同专曲目，不访问外部服务。"""

import json
from collections import Counter

from . import enrichment, validation_evidence
from .settings import Failure
from .storage import digest


def capture(db, cmd, state):
    """仅追加独立快照，原曲目表、录音和人工判断保持不变。"""
    if not cmd.consent:
        raise Failure(403, "invalid_input")
    if state != "完成":
        raise Failure(409, "busy")
    groups = db.execute(
        "SELECT album,songs,result FROM trial_albums WHERE trial=?",
        (cmd.trial,),
    ).fetchall()
    for album, raw, result in groups:
        record = json.loads(result or "{}")
        if "peerEvidence" in record or not record.get("items"):
            continue
        songs = json.loads(raw)
        if not 3 <= len(songs) <= 200:
            continue
        members = db.execute(
            """SELECT t.id,t.sid,t.identity,i.sample,i.result FROM tracks t
            LEFT JOIN trial_items i ON i.track=t.id AND i.trial=?
            WHERE t.scope=? AND t.review=0 AND t.id IN
            (SELECT CAST(key AS INTEGER) FROM json_each(?))""",
            (cmd.trial, cmd.scope, raw),
        ).fetchall()
        if len(members) != len(songs) or not any(m[3] for m in members):
            continue
        identities = Counter(m[2] for m in members)
        peers = {}
        for tid, sid, identity, frozen, saved in members:
            key = str(tid)
            if not identity or identities[identity] != 1 or key not in songs:
                break
            snap = enrichment.snapshot(db, cmd.scope, sid)
            local = snap["local"]
            aid = snap["detail"].get("albumId")
            if (
                not aid
                or aid == "0"
                or digest(cmd.scope, aid) != album
                or snap["track"] != tid
                or snap["raw"].get("albumId", aid) != aid
                or not validation_evidence.valid_snapshot(songs[key], local)
            ):
                break
            if frozen:
                sample = json.loads(frozen)
                if (
                    sample["identity"] != identity
                    or sample["album"] != album
                    or json.loads(saved or "{}").get("status") == "未选中"
                ):
                    break
                if any(
                    local.get(k) != sample["local"].get(k)
                    for k in ("track", "discNumber", "year", "albumArtist")
                ) or set(sample["targets"]) & (
                    set(local["manual"]) | set(snap["locked"])
                ):
                    break
                continue
            if any(
                k in snap["origins"]
                for k in (
                    "title",
                    "artist",
                    "album",
                    "track",
                    "discNumber",
                    "duration",
                    "year",
                    "albumArtist",
                )
            ) or set(local["manual"]) & {"track", "discNumber"}:
                break
            peers[key] = {
                k: local[k]
                for k in (
                    "title",
                    "artist",
                    "album",
                    "duration",
                    "track",
                    "discNumber",
                    "year",
                    "albumArtist",
                )
                if local.get(k)
            }
        else:
            if peers:
                db.execute(
                    """UPDATE trial_albums SET result=json_set(result,'$.peerEvidence',
                    json_object('version',1,'stamp',unixepoch(),'songs',json(?)))
                    WHERE trial=? AND album=? AND json_type(result,'$.peerEvidence') IS NULL""",
                    (json.dumps(peers), cmd.trial, album),
                )


def merge(group, original):
    """按完整成员集合校验快照，拒绝部分过期、空白及覆盖原样本的证据。"""
    evidence = group["record"].get("peerEvidence", {})
    songs = group["songs"]
    peers = evidence.get("songs", {})
    if (
        evidence.get("version") != 1
        or not peers
        or not original
        or set(peers) != songs.keys() - original.keys()
        or any(
            not validation_evidence.valid_snapshot(songs[t], s)
            for t, s in peers.items()
        )
    ):
        return original
    return {**original, **peers}
