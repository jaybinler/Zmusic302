"""只在当前资料库事务内传播已确认的专辑封面，保留逐曲操作记录。"""

import json
import time

from . import album_match, enrichment, field_policy
from .fill import ITEMS
from .settings import Failure
from .storage import digest


def _reviews(db, before, after, undo, reviewed_batch=0):
    """仅更新活跃待办的封面字段，撤销时只恢复本次结案且未再处理的字段。"""
    tid = after["track"]
    event = (before if undo else after)["current"]["coverArt"]
    proof = json.loads(
        db.execute(
            "SELECT evidence FROM online_events WHERE id=?", (event,)
        ).fetchone()[0]
    )
    if undo and not proof.get("coverReviews"):
        return
    rows = db.execute(
        ITEMS
        + """
        SELECT batch,fields,coalesce(remaining,fields),version,route FROM live
        WHERE track=? AND route IN ('待复核','已复核')
        AND EXISTS(SELECT 1 FROM json_each(fields) WHERE value='coverArt')""",
        (tid,),
    ).fetchall()
    logs = {}
    now = int(time.time())
    for bid, raw, left, version, route in rows:
        remaining = json.loads(left)
        if bid == reviewed_batch:
            # 当前批次已由 followup.record 写入人工确认日志，撤销时复用同一个标识。
            logs[str(bid)] = db.execute(
                "SELECT max(id) FROM review_log WHERE track=? AND batch=? AND field='coverArt'",
                (tid, bid),
            ).fetchone()[0]
            continue
        if undo:
            log = db.execute(
                "SELECT max(id) FROM review_log WHERE track=? AND batch=? AND field='coverArt'",
                (tid, bid),
            ).fetchone()[0]
            if (
                not log
                or proof["coverReviews"].get(str(bid)) != log
                or "coverArt" in remaining
            ):
                continue
            remaining = [
                k for k in json.loads(raw) if k in remaining or k == "coverArt"
            ]
        else:
            if route != "待复核" or "coverArt" not in remaining:
                continue
            remaining.remove("coverArt")
        logs[str(bid)] = db.execute(
            "INSERT INTO review_log(batch,track,field,decision,version,stamp) VALUES(?,?,'coverArt',?,?,?)",
            (bid, tid, "撤销封面同步" if undo else "封面同步", after["version"], now),
        ).lastrowid
        db.execute(
            """UPDATE batch_items SET remaining=?,state=?,resolved=?,version=?
            WHERE batch=? AND track=?""",
            (
                json.dumps(remaining),
                "待复核" if remaining else "已复核",
                None if remaining else now,
                after["version"] if version == before["version"] else version,
                bid,
                tid,
            ),
        )
    if logs and not undo:
        proof["coverReviews"] = logs
        db.execute(
            "UPDATE online_events SET evidence=? WHERE id=?",
            (json.dumps(proof, ensure_ascii=False), event),
        )


def _share(db, cmd, snap):
    from .batch_store import ignored_fields

    book = album_match.Book.for_track(db, cmd.scope, snap)
    root = snap["track"]
    group = book.track.get(root)
    parent = snap["current"]["coverArt"]
    if (
        book.confirmed.get(root) != parent
        or digest(snap["local"]["coverArt"]) not in book.values[group]["coverArt"]
    ):
        return 0
    count = 0
    for tid in book.groups[group]:
        if tid == root:
            continue
        target = enrichment.snapshot(db, cmd.scope, book.sids[tid])
        row = book.select(target, ["coverArt"]).get("coverArt")
        if not row or "coverArt" in ignored_fields(db, tid, target["version"]):
            continue
        row.update(coverParent=parent, coverArt=snap["local"]["coverArt"])
        req = cmd.model_copy(
            update={
                "sid": target["sid"],
                "batch": 0,
                "fields": ["coverArt"],
                "version": target["version"],
            }
        )
        enrichment.commit(db, req, row, "自动")
        count += 1
    return count


def local_candidate(db, scope, snap):
    """单曲自动检索前检查同专辑证据、资料库策略和人工决定。"""
    from .batch_store import ignored_fields

    if field_policy.current(db, scope).get(
        "coverArt"
    ) == "忽略" or "coverArt" in ignored_fields(db, snap["track"], snap["version"]):
        return None
    book = album_match.Book.for_track(db, scope, snap)
    return book.select(snap, ["coverArt"]).get("coverArt")


def adopt(db, cmd, snap, cover, chosen, row):
    """联网等待结束后在同一事务复查来源，并分别记载本地和在线证据。"""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if local_candidate(db, cmd.scope, snap) != cover:
        raise Failure(409, "selection_changed")
    if chosen:
        snap = enrichment.commit(
            db, cmd.model_copy(update={"fields": chosen}), row, "自动"
        )
    req = cmd.model_copy(update={"fields": ["coverArt"], "version": snap["version"]})
    return enrichment.commit(db, req, cover, "自动")


def _undo(db, cmd, parent):
    rows = db.execute(
        """SELECT t.sid,t.identity,json_extract(e.evidence,'$.trackIdentity')
        FROM online_current c JOIN online_events e ON e.id=c.event JOIN tracks t ON t.id=c.track
        WHERE t.scope=? AND t.review=0 AND c.field='coverArt' AND e.decision='自动'
        AND json_extract(e.evidence,'$.coverParent')=?
        AND NOT EXISTS(SELECT 1 FROM field_locks l WHERE l.track=t.id AND l.field=c.field)
        AND NOT EXISTS(SELECT 1 FROM online_events n WHERE n.track=t.id AND n.field=c.field AND n.id>e.id)""",
        (cmd.scope, parent),
    ).fetchall()
    count = 0
    for sid, identity, original in rows:
        if digest(identity) != original:
            continue
        target = enrichment.snapshot(db, cmd.scope, sid)
        req = cmd.model_copy(
            update={
                "sid": sid,
                "batch": 0,
                "fields": ["coverArt"],
                "version": target["version"],
            }
        )
        enrichment.commit(db, req, {}, "批次回退")
        count += 1
    return count


def reconcile(db, cmd, before, after, decision, row):
    """与原曲提交共用事务，自动继承不再触发下一轮同步。"""
    if decision == "确认":
        _reviews(db, before, after, False, cmd.batch)
        after["coverSynced"] = _share(db, cmd, after)
    elif decision == "自动" and row.get("source") == "library":
        _reviews(db, before, after, False)
    elif decision in ("撤销", "批次回退"):
        if not after["local"].get("coverArt"):
            _reviews(db, before, after, True)
        if decision == "撤销":
            after["coverReverted"] = _undo(db, cmd, before["current"]["coverArt"])
