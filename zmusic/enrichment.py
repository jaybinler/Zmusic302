"""在线补全使用独立的字段事件和资源表，原始观察及上游标识保持只读。"""

import json
import time
from collections import Counter

from . import review, rules
from .matching import FIELDS
from .settings import Failure
from .storage import digest

MANUAL_TEXT = ("title", "genre", "composer", "lyricist")

MIGRATION = """
BEGIN;
CREATE TABLE IF NOT EXISTS online_sources(source TEXT PRIMARY KEY,enabled INTEGER,timeout INTEGER);
CREATE TABLE IF NOT EXISTS online_resources(hash TEXT PRIMARY KEY,content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS online_events(
 id INTEGER PRIMARY KEY, track INTEGER NOT NULL REFERENCES tracks, field TEXT NOT NULL,
 decision TEXT NOT NULL, previous INTEGER REFERENCES online_events,
 value TEXT, resource TEXT REFERENCES online_resources, evidence TEXT NOT NULL, stamp INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS online_track ON online_events(track,id);
CREATE TABLE IF NOT EXISTS online_current(track INTEGER REFERENCES tracks,field TEXT,event INTEGER REFERENCES online_events,PRIMARY KEY(track,field));
PRAGMA user_version=7;
COMMIT;
"""


def preferences(db, cmd):
    """只保存来源开关和超时，不保存云端密钥。"""
    if cmd.action == "configure":
        db.execute(
            "INSERT OR REPLACE INTO online_sources VALUES(?,?,?)",
            (cmd.source, cmd.enabled, cmd.timeout),
        )
    return {
        s: (bool(enabled), timeout)
        for s, enabled, timeout in db.execute("SELECT * FROM online_sources")
    }


def summary(db, scope, *, record=True):
    """以原调查口径计算分区内实际剩余缺口，按曲目去重。"""
    from .library import Command

    cmd = Command(action="corrections", scope=scope)
    groups, totals, *_ = review._data(db, cmd)
    if record:
        review._record(db, cmd, groups)
    filled = {(r["sid"], r["field"]) for r in groups["修正候选"] if r.get("effective")}
    filled.update(
        (s, k)
        for s, k in db.execute(
            "SELECT t.sid,c.field FROM online_current c JOIN tracks t ON t.id=c.track WHERE t.scope=? AND t.review=0",
            (scope,),
        )
    )
    pending, priority, labels = {}, set(), {}
    before, after, unknown = Counter(), Counter(), Counter()
    for r in groups["补全需求"]:
        k, s = r["field"], r["sid"]
        if r["reason"] == "未完全验证":
            unknown[k] += 1
            continue
        if k not in FIELDS:
            continue
        before[k] += 1
        if (s, k) in filled:
            continue
        after[k] += 1
        if r["reason"] == "仍需在线补全":
            pending.setdefault(s, []).append(k)
            if k in ("coverArt", "lyrics", "artist", "album"):
                priority.add(s)
    for r in groups["全部字段"]:
        if r["field"] in ("title", "artist", "album") and r["sid"] in pending:
            labels.setdefault(r["sid"], {})[r["field"]] = r["right"] or r["left"]
    return {
        "total": totals["样本"],
        "unknown": unknown,
        "before": before,
        "after": after,
        "priority": len(priority),
        "songs": [
            dict(sid=s, missing=pending[s], **labels.get(s, {}))
            for s in sorted(pending, key=lambda s: (s not in priority, s))
        ],
    }


def snapshot(db, scope, sid):
    """返回可比较值、当前来源及并发版本。凭据、路径、音频均不进入预览。"""
    track = db.execute(
        "SELECT id,identity FROM tracks WHERE scope=? AND sid=? AND review=0",
        (scope, sid),
    ).fetchone()
    if not track:
        raise Failure(409, "selection_changed")
    tid = track[0]
    obs = {
        src: json.loads(v)
        for src, v in db.execute(
            "SELECT source,value FROM observations WHERE track=? AND verified=1", (tid,)
        )
    }
    raw, detail = obs.get("原曲", {}), obs.get("getSong", {})
    base = {**raw, **detail}
    internal, manual, origins = {}, set(), {}
    for k, original, target, candidate, decision, confidence in db.execute(
        """SELECT c.field,c.original,c.target,c.candidate,c.decision,c.confidence FROM corrections c JOIN run_items i ON i.signature=c.signature JOIN correction_runs r ON r.id=i.run WHERE r.active=1 AND r.scope=? AND c.sid=? AND c.scope=r.scope""",
        (scope, sid),
    ):
        if (original or "", target or "") != (raw.get(k, ""), detail.get(k, "")):
            continue
        internal[k] = candidate
        if decision:
            manual.add(k)
        if decision == "确认" or not decision and confidence == "高":
            base[k] = candidate
            origins[k] = "内部确认" if decision else "内部修正"
    resource = obs.get("资源", {})
    local_image = db.execute(
        "SELECT preview FROM assets WHERE track=?", (tid,)
    ).fetchone()
    if local_image and "原曲" in obs:
        base["coverArt"] = internal["coverArt"] = local_image[0]
    if resource.get("直连 getCoverArt") == "可用":
        cached = db.execute(
            "SELECT preview FROM covers WHERE track=?", (tid,)
        ).fetchone()
        if cached:
            base["coverArt"] = cached[0]
            origins["coverArt"] = "极音乐 · 缓存缩略图"
    base["lyricHashes"] = list(obs.get("歌词指纹", {}).values())
    if not base.get("lyrics"):
        base["lyrics"] = obs.get("伴随", {}).get("lyrics", "")
    if resource.get("直连 getCoverArt") == "可用" or resource.get("伴随封面") == "可用":
        base["coverArt"] = base.get("coverArt") or "已有封面"
    if "同步歌词" in resource.values():
        base["synced"] = True
    current = {}
    for r in db.execute(
        """SELECT e.*,a.content FROM online_current c JOIN online_events e ON c.event=e.id LEFT JOIN online_resources a ON a.hash=e.resource WHERE c.track=?""",
        (tid,),
    ):
        k = r["field"]
        current[k] = r["id"]
        if r["decision"] == "专辑确认":
            manual.add(k)
        base[k] = r["content"] or r["value"]
        proof = json.loads(r["evidence"])
        source = (proof.get("coverSource") if k == "coverArt" else None) or proof[
            "source"
        ]
        origins[k] = (
            r["decision"]
            + " · "
            + source
            + " · "
            + (proof.get("release") or proof["id"])
        )
        if k == "coverArt" and source == "library":
            origins[k] = "同专辑继承 · " + proof.get("peerBasis", "资料库")
    manual.update(
        r[0]
        for r in db.execute(
            "SELECT DISTINCT field FROM online_events WHERE track=? AND decision NOT IN ('自动','锁定','解锁','批次回退','专辑确认')",
            (tid,),
        )
    )
    locks = {}
    for k, value in db.execute(
        "SELECT field,value FROM field_locks WHERE track=?", (tid,)
    ):
        locks[k] = value
        base[k] = value
        manual.add(k)
        origins[k] = "已锁定 · " + origins.get(k, "本地")
    events = [
        dict(r)
        for r in db.execute(
            "SELECT id,field,decision,stamp,evidence,resource,value FROM online_events WHERE track=? ORDER BY id DESC LIMIT 60",
            (tid,),
        )
    ]
    for e in events:
        e["evidence"] = json.loads(e["evidence"])
    fields = [
        {
            "field": k,
            "left": raw.get(k, "") if "原曲" in obs else None,
            "right": detail.get(k, "") if "getSong" in obs else None,
            "label": "",
        }
        for k in rules.FIELDS
    ]
    needs = dict(review._needs(obs, fields, False))
    missing = [
        k
        for k, status in needs.items()
        if status == "仍需在线补全" and k not in current and k not in manual
    ]
    base.update(
        missing=missing,
        manual=sorted(manual),
        multi="/" in base.get("discNumber", "") or base.get("discNumber", "1") != "1",
    )
    version = digest(
        scope,
        sid,
        tuple(track),
        obs,
        base,
        internal,
        current,
        locks,
        events[0]["id"] if events else None,
    )
    # 派生提示不改变旧库版本指纹，不写入用户标签。
    from .field_policy import marker

    folder = db.execute("SELECT label FROM track_dirs WHERE track=?", (tid,)).fetchone()
    hints = {
        marker(base.get("album", "")),
        marker(base.get("title", "")),
        marker(folder[0] if folder else ""),
        base.get("discHint", ""),
    } - {""}
    if hints:
        base["discHint"] = next(iter(hints)) if len(hints) == 1 else "冲突"
    # 无效的 getCoverArt 引用仍保留在详情与原始版本指纹中，不能抵消已核实的封面缺口。
    if (
        "coverArt" in missing
        and "coverArt" not in internal
        and "coverArt" not in origins
        and resource.get("直连 getCoverArt") in ("无效图片", "无资源", "缺少引用")
    ):
        base.pop("coverArt", None)
    return {
        "needs": needs,
        "track": tid,
        "sid": sid,
        "version": version,
        "local": base,
        "detail": detail,
        "raw": raw,
        "internal": internal,
        "origins": origins,
        "current": current,
        "locked": sorted(locks),
        "events": events,
    }


def commit(db, cmd, row, decision, *, defer_cover=False):
    """校验最新状态后原子提交，撤销只恢复当前字段的直接前驱。"""
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    state = snapshot(db, cmd.scope, cmd.sid)
    if cmd.version != state["version"]:
        raise Failure(409, "selection_changed")
    tid = state["track"]
    if cmd.batch and decision == "确认":
        required = {row["source"]}
        if "coverArt" in cmd.fields and row.get("coverSource"):
            required.add(row["coverSource"])
        enabled = {
            r[0]
            for r in db.execute("SELECT source FROM online_sources WHERE enabled=1")
        }
        if not required <= enabled:
            raise Failure(409, "source_disabled")
    if not cmd.fields or len(set(cmd.fields)) != len(cmd.fields):
        raise Failure(400, "invalid_input")
    for k in cmd.fields:
        prev = state["current"].get(k)
        if k not in FIELDS and not (
            k in MANUAL_TEXT
            and not cmd.batch
            and decision in ("编辑", "锁定", "解锁", "撤销")
        ):
            raise Failure(400, "invalid_input")
        if k in state["locked"] and decision != "解锁":
            raise Failure(409, "field_locked")
        if decision in ("锁定", "解锁"):
            if decision == "锁定":
                db.execute(
                    "INSERT INTO field_locks VALUES(?,?,?)",
                    (tid, k, state["local"].get(k, "")),
                )
            elif not db.execute(
                "DELETE FROM field_locks WHERE track=? AND field=?", (tid, k)
            ).rowcount:
                raise Failure(409, "selection_changed")
            db.execute(
                "INSERT INTO online_events(track,field,decision,previous,evidence,stamp) VALUES(?,?,?,?,?,?)",
                (tid, k, decision, prev, "{}", int(time.time())),
            )
            continue
        if decision in ("撤销", "批次回退") and not prev:
            raise Failure(409, "selection_changed")
        value, ref = None, None
        proof = {
            a: b
            for a, b in row.items()
            if a not in ("lyrics", "coverArt", "coverPixels", "coverArea")
        }
        if cmd.batch:
            proof["reviewBatch"] = cmd.batch
        if decision in ("自动", "专辑确认"):
            proof["trackIdentity"] = digest(
                db.execute("SELECT identity FROM tracks WHERE id=?", (tid,)).fetchone()[
                    0
                ]
            )
        if decision in ("撤销", "批次回退"):
            dest = db.execute(
                "SELECT previous FROM online_events WHERE id=? AND track=? AND field=?",
                (prev, tid, k),
            ).fetchone()[0]
            proof = {"restored": dest}
        else:
            if not row.get(k) or (decision != "拒绝" and k in row["blocked"]):
                raise Failure(400, "invalid_input")
            value = row[k]
            if k in ("lyrics", "coverArt"):
                proof["hash"] = digest(value)
            if decision == "拒绝":
                value = None
            elif k in ("lyrics", "coverArt"):
                ref = digest(value)
                db.execute(
                    "INSERT OR IGNORE INTO online_resources VALUES(?,?)", (ref, value)
                )
                value = None
        event = db.execute(
            "INSERT INTO online_events(track,field,decision,previous,value,resource,evidence,stamp) VALUES(?,?,?,?,?,?,?,?)",
            (
                tid,
                k,
                decision,
                prev,
                value,
                ref,
                json.dumps(proof, ensure_ascii=False),
                int(time.time()),
            ),
        ).lastrowid
        if decision == "拒绝":
            continue
        if decision not in ("撤销", "批次回退"):
            dest = event
        if dest:
            db.execute(
                "INSERT OR REPLACE INTO online_current VALUES(?,?,?)", (tid, k, dest)
            )
        else:
            db.execute("DELETE FROM online_current WHERE track=? AND field=?", (tid, k))
    after = snapshot(db, cmd.scope, cmd.sid)
    if cmd.batch and decision in ("确认", "编辑", "锁定", "拒绝"):
        from .followup import record

        record(db, cmd, after, decision, cmd.fields)
    if "coverArt" in cmd.fields and not defer_cover:
        from .cover_share import reconcile

        reconcile(db, cmd, state, after, decision, row)
    return after
