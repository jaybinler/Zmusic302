"""批量补全的持久化与事务边界。所有方法均由 Catalog 的互斥连接调用。"""

import json
import re
import time
from collections import Counter

from . import enrichment as store
from . import matching, rescore, rules
from .online import Request
from .settings import Failure
from .storage import digest

MIGRATION = """
BEGIN;
CREATE TABLE IF NOT EXISTS track_dirs(track INTEGER PRIMARY KEY REFERENCES tracks, folder TEXT, label TEXT);
CREATE TABLE IF NOT EXISTS field_locks(track INTEGER REFERENCES tracks,field TEXT,value TEXT, PRIMARY KEY(track,field));
CREATE TABLE IF NOT EXISTS batches(id INTEGER PRIMARY KEY,scope TEXT,state TEXT,stamp INTEGER,options TEXT,reason TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS batch_items(batch INTEGER REFERENCES batches,track INTEGER REFERENCES tracks,
 state TEXT,version TEXT,signature TEXT,fields TEXT,title TEXT,reason TEXT DEFAULT '',candidates TEXT DEFAULT '[]',
 PRIMARY KEY(batch,track));
CREATE INDEX IF NOT EXISTS queue_state ON batch_items(batch,state,track);
CREATE INDEX IF NOT EXISTS last_result ON batch_items(track,batch DESC);
CREATE TABLE IF NOT EXISTS batch_events(event INTEGER PRIMARY KEY REFERENCES online_events,batch INTEGER REFERENCES batches);
CREATE INDEX IF NOT EXISTS events_batch ON batch_events(batch);
PRAGMA user_version=8;
COMMIT;
"""


def manual(db, cmd):
    """编辑只允许文本和合法数值。封面必须通过来源图片校验，歌词仍需通过时间轴校验。"""
    if len(cmd.fields) != 1:
        raise Failure(400, "invalid_input")
    if cmd.action != "edit":
        return store.commit(db, cmd, {}, "锁定" if cmd.action == "lock" else "解锁")
    k = cmd.fields[0]
    v = cmd.value.strip()
    if (
        k not in matching.FIELDS
        or k == "coverArt"
        or len(v) > (32000 if k == "lyrics" else 512)
        or rules.validity(k, v) != "有效"
        or re.search(r"(?i)://|[\x00-\x08]|(?:token|cookie|password|accesskey)=", v)
    ):
        raise Failure(400, "invalid_input")
    local = store.snapshot(db, cmd.scope, cmd.sid)["local"]
    row = matching.assess(local, {"source": "人工", "id": cmd.sid, k: v})
    if k == "lyrics":
        _, problem = matching._timeline(local, row)
        if problem:
            raise Failure(400, "invalid_input")
        row["blocked"].pop(k, None)
    return store.commit(db, cmd, row, "编辑")


def _tracks(db, scope):
    from .workspace import album_key, sync

    sync(db, scope)
    for r in db.execute(
        """SELECT t.id,t.sid,d.folder,d.label,i.summary AS value FROM tracks t JOIN song_index i ON i.track=t.id
        LEFT JOIN track_dirs d ON d.track=t.id
        WHERE t.scope=? AND t.review=0 ORDER BY t.id""",
        (scope,),
    ):
        song = json.loads(r["value"] or "{}")
        yield {
            "sid": r["sid"],
            "id": r["id"],
            "folder": r["folder"],
            "label": r["label"],
            "title": song.get("title", r["sid"]),
            "artist": song.get("artist", ""),
            "album": song.get("album", ""),
            "albumKey": album_key(song),
        }


def options(db, scope):
    """提供当前分区选择器标签和摘要标识，避免返回目录路径。"""
    return list(_tracks(db, scope))


def _options(db, cmd):
    enabled = [
        s
        for (s,) in db.execute(
            "SELECT source FROM online_sources WHERE enabled=1 ORDER BY source"
        )
    ]
    if not set(enabled) - {"caa"}:
        raise Failure(409, "source_disabled")
    if not cmd.fields or not set(cmd.fields) <= set(matching.FIELDS):
        raise Failure(400, "invalid_input")
    return {
        "sources": enabled,
        "fields": sorted(set(cmd.fields)),
        "auto": cmd.auto,
        "delay": cmd.delay,
        "incremental": cmd.incremental,
        "folder": cmd.folder,
        "album": cmd.album,
    }


def plan(db, cmd, dispatch=None):
    """启动时重算范围并校验预览指纹，固定候选曲目、来源和目标字段。"""
    opt = _options(db, cmd)
    if cmd.selected and not cmd.ids:
        raise Failure(400, "invalid_input")
    frozen = {}
    if cmd.scan:
        task = db.execute("SELECT scope FROM tasks WHERE id=?", (cmd.scan,)).fetchone()
        if not task or task[0] != cmd.scope:
            raise Failure(404, "task_missing")
        frozen = {
            sid: json.loads(value)
            for sid, value in db.execute(
                """SELECT sid,frozen FROM work WHERE task=? AND result='缺失'
                AND instr(lower(sid||json_extract(frozen,'$.summary')),lower(?))
                AND (?='' OR EXISTS(SELECT 1 FROM json_each(frozen,'$.gaps') WHERE value=?))""",
                (cmd.scan, cmd.scan_query, cmd.scan_field, cmd.scan_field),
            )
        }
        opt["scan"] = cmd.scan
        opt.update(scan_query=cmd.scan_query, scan_field=cmd.scan_field)
    if dispatch:
        opt.update(sources=dispatch["sources"], dispatch=True)
    chosen = set(cmd.ids)
    items = []
    counts = Counter()
    for t in _tracks(db, cmd.scope):
        if (
            cmd.scan
            and t["sid"] not in frozen
            or chosen
            and t["sid"] not in chosen
            or cmd.folder
            and t["folder"] != cmd.folder
            or cmd.album
            and t["albumKey"] != cmd.album
        ):
            continue
        snap = store.snapshot(db, cmd.scope, t["sid"])
        local = snap["local"]
        fields = [
            k for k in opt["fields"] if k in local["missing"] and not local.get(k)
        ]
        if cmd.scan:
            record = frozen[t["sid"]]
            fields = [k for k in fields if k in record["gaps"]]
            identity = db.execute(
                "SELECT identity FROM tracks WHERE id=?", (t["id"],)
            ).fetchone()[0]
            if not identity or identity != record.get("identity"):
                fields = []
        if dispatch:
            for bid, targets in db.execute(
                "SELECT batch,fields FROM batch_items WHERE track=? AND (state='待执行' OR (state='待复核' AND version=?))",
                (t["id"], snap["version"]),
            ):
                existing = set(json.loads(targets))
                if existing.intersection(fields):
                    db.execute(
                        "INSERT OR IGNORE INTO scan_links VALUES(?,?)", (cmd.scan, bid)
                    )
                    fields = [k for k in fields if k not in existing]
        sig = digest(snap["version"], opt["sources"], fields, cmd.auto)
        reason = ""
        if not fields:
            reason = "无可补缺项或已保护"
        elif cmd.incremental:
            old = db.execute(
                """SELECT signature,i.state,reason FROM batch_items i WHERE track=? AND state NOT IN ('待执行','已取消') AND (state!='跳过' OR reason='没有匹配候选') ORDER BY batch DESC LIMIT 1""",
                (t["id"],),
            ).fetchone()
            if old and old[0] == sig and old[1] in ("成功", "待复核", "已复核", "跳过"):
                reason = "资料未变化"
        if not reason:
            counts.update(fields)
        items.append(
            (
                t["id"],
                "跳过" if reason else "待执行",
                snap["version"],
                sig,
                json.dumps(fields),
                local.get("title") or t["title"],
                reason,
            )
        )
    token = digest(cmd.scope, opt, items)
    pending = sum(i[1] == "待执行" for i in items)
    if cmd.action == "preview":
        return {
            "token": token,
            "total": len(items),
            "pending": pending,
            "counts": counts,
            "sources": opt["sources"],
        }
    if dispatch and not pending:
        return None
    if not pending or not dispatch and token != cmd.token:
        raise Failure(409, "selection_changed")
    bid = db.execute(
        "INSERT INTO batches(scope,state,stamp,options) VALUES(?,'运行中',?,?)",
        (cmd.scope, int(time.time()), json.dumps(opt)),
    ).lastrowid
    db.executemany(
        "INSERT INTO batch_items(batch,track,state,version,signature,fields,title,reason) VALUES(?,?,?,?,?,?,?,?)",
        ((bid, *i) for i in items),
    )
    if cmd.request_id:
        db.execute(
            "INSERT INTO request_keys VALUES(?,'batch',?,?)",
            (cmd.scope, cmd.request_id, bid),
        )
    if cmd.scan:
        db.execute("INSERT INTO scan_links VALUES(?,?)", (cmd.scan, bid))
    return bid


def claim(db):
    """同一事务创建批次和关联记录，禁止擅自更换或增加来源。"""
    from .batch import BatchRequest

    for (
        scan,
        scope,
        raw,
    ) in db.execute("""SELECT d.scan,t.scope,t.options FROM scan_dispatch d JOIN tasks t ON t.id=d.scan
    WHERE d.state IN ('等待','等待来源') ORDER BY d.scan""").fetchall():
        options = json.loads(raw)
        enabled = {
            s
            for (s,) in db.execute("SELECT source FROM online_sources WHERE enabled=1")
        }
        if not set(options["sources"]) <= enabled:
            db.execute(
                "UPDATE scan_dispatch SET state='等待来源' WHERE scan=?", (scan,)
            )
            continue
        cmd = BatchRequest(
            action="start", scope=scope, scan=scan, fields=options["fields"], auto=True
        )
        bid = plan(db, cmd, options)
        linked = db.execute("SELECT 1 FROM scan_links WHERE scan=?", (scan,)).fetchone()
        db.execute(
            "UPDATE scan_dispatch SET state=?,batch=? WHERE scan=?",
            ("已派发" if bid else "已关联" if linked else "无需补全", bid, scan),
        )
        if bid:
            return scope, bid
    return None


def _job(db, scope, bid):
    row = db.execute(
        "SELECT * FROM batches WHERE scope=? AND id=?", (scope, bid)
    ).fetchone()
    if not row:
        raise Failure(404, "not_found")
    return row


def view(db, cmd):
    """按状态分页返回任务，不在轮询中传输资源。"""
    from .replay import explain

    jobs = [
        dict(r)
        for r in db.execute(
            "SELECT id,state,stamp,reason FROM batches WHERE scope=? ORDER BY id DESC",
            (cmd.scope,),
        )
    ]
    if not jobs:
        return {"jobs": []}
    bid = cmd.batch or jobs[0]["id"]
    job = _job(db, cmd.scope, bid)
    counts = dict(
        db.execute(
            "SELECT state,count(*) FROM batch_items WHERE batch=? GROUP BY state",
            (bid,),
        )
    )
    query = """SELECT sid,title,state,reason,fields FROM batch_items i JOIN tracks t ON t.id=i.track
        WHERE batch=? AND (?='' OR state=?)"""
    args = [bid, cmd.status, cmd.status]
    if cmd.source or cmd.score or cmd.conflict:
        query += """ AND EXISTS(SELECT 1 FROM json_each(i.candidates) c
        WHERE (?='' OR json_extract(c.value,'$.source')=?) AND json_extract(c.value,'$.score')>=?
        AND instr(json_extract(c.value,'$.conflicts'),?)>0)"""
        args.extend([cmd.source, cmd.source, cmd.score, cmd.conflict])
    rows = db.execute(
        query + " ORDER BY i.track LIMIT 31 OFFSET ?", (*args, cmd.page * 30)
    ).fetchall()
    return {
        "jobs": jobs,
        "batch": bid,
        "counts": counts,
        "retries": [
            r[0]
            for r in db.execute(
                "SELECT id FROM batches WHERE scope=? AND json_extract(options,'$.retryOf')=?",
                (cmd.scope, bid),
            )
        ],
        "atReview": db.execute(
            "SELECT count(*) FROM batch_items WHERE batch=? AND original='待复核'",
            (bid,),
        ).fetchone()[0],
        "scans": [
            r[0]
            for r in db.execute("SELECT scan FROM scan_links WHERE batch=?", (bid,))
        ],
        "options": json.loads(job["options"]),
        "more": len(rows) > 30,
        "items": [
            dict(dict(r), fields=json.loads(r["fields"]), reason=explain(r["reason"]))
            for r in rows[:30]
        ],
    }


def transition(db, cmd):
    """校验任务状态；仅重新排队失败项，已完成曲目保持不动。"""
    job = _job(db, cmd.scope, cmd.batch)
    allowed = {
        "pause": ("运行中",),
        "resume": ("暂停", "中断"),
        "cancel": ("运行中", "暂停", "中断"),
        "retry": ("完成", "已取消"),
        "rollback": ("完成", "已取消"),
    }
    if job["state"] not in allowed[cmd.action]:
        raise Failure(409, "selection_changed")
    bid = job["id"]
    if cmd.action == "rollback":
        return _rollback(db, cmd)
    if cmd.action == "retry" and cmd.linked:
        opts = json.loads(job["options"])
        _check_sources(db, opts)
        opts["retryOf"] = bid
        child = db.execute(
            "INSERT INTO batches(scope,state,stamp,options) VALUES(?,'运行中',?,?)",
            (cmd.scope, int(time.time()), json.dumps(opts)),
        ).lastrowid
        if not db.execute(
            """INSERT INTO batch_items(batch,track,state,version,signature,fields,title,candidates)
        SELECT ?,track,'待执行',version,signature,fields,title,candidates FROM batch_items i JOIN tracks t ON t.id=i.track
        WHERE batch=? AND state='失败' AND t.scope=? AND (?='' OR sid=?)""",
            (child, bid, cmd.scope, cmd.sid, cmd.sid),
        ).rowcount:
            raise Failure(409, "selection_changed")
        db.execute(
            "INSERT INTO scan_links SELECT scan,? FROM scan_links WHERE batch=?",
            (child, bid),
        )
        return child
    if cmd.action == "cancel":
        db.execute(
            "UPDATE batch_items SET state='已取消' WHERE batch=? AND state='待执行'",
            (bid,),
        )
    if (
        cmd.action == "retry"
        and not db.execute(
            """UPDATE batch_items SET state='待执行',reason='' WHERE batch=? AND state='失败'
            AND (?='' OR track IN (SELECT id FROM tracks WHERE scope=? AND sid=?))""",
            (bid, cmd.sid, cmd.scope, cmd.sid),
        ).rowcount
    ):
        raise Failure(409, "selection_changed")
    state = {"pause": "暂停", "cancel": "已取消"}.get(cmd.action, "运行中")
    if state == "运行中":
        _check_sources(db, json.loads(job["options"]))
    db.execute("UPDATE batches SET state=?,reason='' WHERE id=?", (state, bid))
    return bid


def _check_sources(db, opt):
    if opt.get("parent"):
        # 离线重评不依赖开关，补取只允许原先选定且当前仍启用的来源。
        return (
            {
                s: True
                for (s,) in db.execute(
                    "SELECT source FROM online_sources WHERE enabled=1"
                )
                if s in opt["details"]
            }
            if opt["details"]
            else {}
        )
    prefs = store.preferences(db, Request(action="overview"))
    if not all(prefs.get(s, (False,))[0] for s in opt["sources"]):
        raise Failure(409, "source_disabled")
    return {s: prefs[s] for s in opt["sources"]}


def next_item(db, scope, bid):
    """保留待执行标记直至结果提交，进程中断后可安全重新领取。"""
    job = _job(db, scope, bid)
    if job["state"] != "运行中":
        return None
    r = db.execute(
        """SELECT i.*,t.sid FROM batch_items i JOIN tracks t ON i.track=t.id
        WHERE i.batch=? AND i.state='待执行' ORDER BY i.track LIMIT 1""",
        (bid,),
    ).fetchone()
    if not r:
        db.execute("UPDATE batches SET state='完成' WHERE id=?", (bid,))
        return None
    opt = json.loads(job["options"])
    item = dict(r)
    if opt.get("parent"):
        item["valid"] = bool(
            db.execute(
                "SELECT 1 FROM batch_items WHERE batch=? AND track=? AND state='待复核' AND version=?",
                (opt["parent"], item["track"], item["version"]),
            ).fetchone()
        )
    return item, opt, _check_sources(db, opt)


def halt(db, bid, reason):
    """保留剩余工作以便人工继续。"""
    db.execute(
        "UPDATE batches SET state='暂停',reason=? WHERE id=? AND state='运行中'",
        (reason, bid),
    )


def _compact(rows):
    # 每个来源最多三条候选。封面按发行标识重新获取，避免为待核对记录保存大图。
    counts = Counter()
    saved = []
    for r in rows:
        src = r["source"]
        if counts[src] >= 3:
            continue
        counts[src] += 1
        row = {
            k: v for k, v in r.items() if k not in ("coverArt", "image", "coverSource")
        }
        if "loaded" in row:
            row["loaded"] = False
            row.pop("lyrics", None)
        saved.append(row)
    return json.dumps(saved, ensure_ascii=False)


def finish(db, cmd, item, rows, fields, status, reason):
    """原子更新曲目、事件归属和进度，拒绝过期或已取消的写入。"""
    db.execute("BEGIN IMMEDIATE")
    bid = item["batch"]
    if _job(db, cmd.scope, bid)["state"] != "运行中":
        return
    tid = item["track"]
    if (
        db.execute(
            "SELECT state FROM batch_items WHERE batch=? AND track=?", (bid, tid)
        ).fetchone()[0]
        != "待执行"
    ):
        return
    version = item["version"]
    sig = item["signature"]
    if status == "待复核" and not rows:
        if store.snapshot(db, cmd.scope, cmd.sid)["version"] != version:
            raise Failure(409, "selection_changed")
    if rows:
        opt = json.loads(_job(db, cmd.scope, bid)["options"])
        if (
            opt.get("parent")
            and not db.execute(
                "SELECT 1 FROM batch_items WHERE batch=? AND track=? AND state='待复核' AND version=?",
                (opt["parent"], tid, version),
            ).fetchone()
        ):
            db.execute(
                "UPDATE batch_items SET state='跳过',reason='原记录已复核' WHERE batch=? AND track=?",
                (bid, tid),
            )
            return
        snap = store.snapshot(db, cmd.scope, cmd.sid)
        if snap["version"] != version:
            raise Failure(409, "selection_changed")
        if fields:
            # 字段可以来自不同录音来源，各自写入真实证据；同一事务中任一步失败全部回滚。
            for k, row in fields.items():
                snap = store.commit(
                    db,
                    cmd.model_copy(update={"fields": [k], "version": snap["version"]}),
                    row,
                    "自动",
                )
            version = snap["version"]
            remaining = [k for k in json.loads(item["fields"]) if k not in fields]
            sig = digest(version, opt["sources"], remaining, opt["auto"])
            db.executemany(
                "INSERT INTO batch_events VALUES(?,?)",
                ((snap["current"][k], bid) for k in fields),
            )
    db.execute(
        "UPDATE batch_items SET state=?,reason=?,candidates=?,version=?,signature=? WHERE batch=? AND track=?",
        (status, reason, _compact(rows), version, sig, bid, tid),
    )


def review_rows(db, cmd):
    """刷新已存候选的评分并核对版本，阻止跨分区或过期采纳。"""
    _job(db, cmd.scope, cmd.batch)
    snap = store.snapshot(db, cmd.scope, cmd.sid)
    r = db.execute(
        "SELECT candidates,version FROM batch_items WHERE batch=? AND track=?",
        (cmd.batch, snap["track"]),
    ).fetchone()
    if not r or snap["version"] != cmd.version or r[1] != cmd.version:
        raise Failure(409, "selection_changed")
    return rescore.rank(snap["local"], json.loads(r[0]))


def reviewed(db, cmd):
    """由用户确认结束该曲目的复核。"""
    _job(db, cmd.scope, cmd.batch)
    snap = store.snapshot(db, cmd.scope, cmd.sid)
    if (
        cmd.token != snap["version"]
        or not db.execute(
            "UPDATE batch_items SET state='已复核',resolved=cast(strftime('%s','now') AS integer) WHERE batch=? AND track=? AND state='待复核'",
            (cmd.batch, snap["track"]),
        ).rowcount
    ):
        raise Failure(409, "selection_changed")


def _rollback(db, cmd):
    db.execute("BEGIN IMMEDIATE")
    changed = protected = 0
    events = db.execute(
        """SELECT e.id,t.sid,e.field,c.event,t.review,EXISTS(
        SELECT 1 FROM online_events n WHERE n.track=e.track AND n.field=e.field AND n.id>e.id)
        FROM batch_events b JOIN online_events e ON e.id=b.event JOIN tracks t ON t.id=e.track
        LEFT JOIN online_current c ON c.track=e.track AND c.field=e.field WHERE b.batch=? AND t.scope=?""",
        (cmd.batch, cmd.scope),
    ).fetchall()
    for eid, sid, k, current, review, later in events:
        if current != eid or review or later:
            protected += 1
            continue
        snap = store.snapshot(db, cmd.scope, sid)
        store.commit(
            db,
            Request(
                action="undo",
                scope=cmd.scope,
                sid=sid,
                version=snap["version"],
                fields=[k],
            ),
            {},
            "批次回退",
        )
        changed += 1
    db.execute("UPDATE batches SET state='已回退' WHERE id=?", (cmd.batch,))
    return {"changed": changed, "protected": protected}


def has_pending(db, bid):
    """最后一首完成即结束，避免在无剩余任务时触发退避或自动暂停。"""
    if db.execute(
        "SELECT 1 FROM batch_items WHERE batch=? AND state='待执行' LIMIT 1", (bid,)
    ).fetchone():
        return True
    db.execute("UPDATE batches SET state='完成' WHERE id=? AND state='运行中'", (bid,))
    return False
