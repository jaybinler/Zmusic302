"""按批次记录逐字段复核决定，保留原候选版本和原批次统计。"""

import json
import time

from . import enrichment
from .fill import ITEMS
from .settings import Failure


def migrate(db):
    """在同一事务中增加复核日志和剩余字段，旧记录保留原状态。"""
    column = (
        ""
        if db.execute(
            "SELECT 1 FROM pragma_table_info('batch_items') WHERE name='remaining'"
        ).fetchone()
        else "ALTER TABLE batch_items ADD COLUMN remaining TEXT;"
    )
    db.executescript(f"""
    BEGIN;
    {column}
    CREATE TABLE IF NOT EXISTS review_log(
      id INTEGER PRIMARY KEY,batch INTEGER NOT NULL REFERENCES batches,track INTEGER NOT NULL REFERENCES tracks,
      field TEXT NOT NULL,decision TEXT NOT NULL,version TEXT NOT NULL,stamp INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS review_history ON review_log(batch,track,id);
    CREATE INDEX IF NOT EXISTS review_version ON review_log(track,version,field,id);
    UPDATE batch_items AS i SET remaining=(
      SELECT json_group_array(f.value) FROM json_each(i.fields) f WHERE NOT EXISTS(
        SELECT 1 FROM batch_events b JOIN online_events e ON e.id=b.event
        WHERE b.batch=i.batch AND e.track=i.track AND e.field=f.value))
      WHERE state IN ('待复核','已复核') AND remaining IS NULL;
    PRAGMA user_version=10;
    COMMIT;
    """)


def _item(db, cmd, snap):
    row = db.execute(
        ITEMS
        + """SELECT i.state,i.version,i.fields,coalesce(i.remaining,i.fields) remaining
        FROM live i JOIN batches b ON b.id=i.batch
        WHERE i.route NOT IN ('已转交','已回退') AND b.scope=? AND b.id=? AND i.track=?""",
        (cmd.scope, cmd.batch, snap["track"]),
    ).fetchone()
    if not row or row["state"] not in ("待复核", "已复核"):
        raise Failure(409, "selection_changed")
    return row


def detail(db, cmd):
    """返回任务范围内的待办和最近的操作，不传输候选正文。"""
    snap = enrichment.snapshot(db, cmd.scope, cmd.sid)
    row = _item(db, cmd, snap)
    log = [
        dict(r)
        for r in db.execute(
            """SELECT field,decision,stamp FROM review_log
        WHERE batch=? AND track=? ORDER BY id DESC LIMIT 50""",
            (cmd.batch, snap["track"]),
        )
    ]
    return dict(
        version=snap["version"],
        canReopen=bool(
            set(json.loads(row["fields"])).intersection(snap["local"]["missing"])
        ),
        state=row["state"],
        remaining=json.loads(row["remaining"]),
        stale=row["version"] != snap["version"],
        history=log,
    )


def record(db, cmd, snap, decision, fields):
    """与字段写入共用事务，只有当前批次的未处理字段可以结案。"""
    row = _item(db, cmd, snap)
    reopening = decision == "重新打开"
    if row["state"] != ("已复核" if reopening else "待复核"):
        raise Failure(409, "selection_changed")
    pending = json.loads(row["remaining"])
    if reopening:
        pending = [
            k for k in json.loads(row["fields"]) if k in snap["local"]["missing"]
        ]
        fields = pending
    elif decision == "保留现状":
        fields = pending
    elif not fields or not set(fields) <= set(pending):
        raise Failure(409, "selection_changed")
    if not reopening and decision != "拒绝":
        pending = [k for k in pending if k not in fields]
    if reopening and not pending:
        raise Failure(409, "selection_changed")
    now = int(time.time())
    db.executemany(
        "INSERT INTO review_log(batch,track,field,decision,version,stamp) VALUES(?,?,?,?,?,?)",
        (
            (cmd.batch, snap["track"], k, decision, snap["version"], now)
            for k in set(fields)
        ),
    )
    db.execute(
        "UPDATE batch_items SET remaining=?,state=?,resolved=? WHERE batch=? AND track=?",
        (
            json.dumps(pending),
            "待复核" if pending else "已复核",
            None if pending else now,
            cmd.batch,
            snap["track"],
        ),
    )


def decide(db, cmd):
    """核对最新资料后忽略、结案或重新打开，绝不改动当前曲目值。"""
    snap = enrichment.snapshot(db, cmd.scope, cmd.sid)
    if snap["version"] != cmd.token:
        raise Failure(409, "selection_changed")
    record(
        db,
        cmd,
        snap,
        {"ignore": "忽略", "reviewed": "保留现状", "reopen": "重新打开"}[cmd.action],
        cmd.fields,
    )
    return detail(db, cmd)


def counts(db, cmd):
    """进入待处理时统计原曲与极音乐冲突曲数、缺少可靠专辑 ID 的归属待办。"""
    from . import investigation, quality, rules

    conflicts = 0
    for left, right in db.execute(
        """SELECT a.value,b.value FROM tracks t
        JOIN observations a ON a.track=t.id AND a.verified=1 AND a.source='原曲'
        JOIN observations b ON b.track=t.id AND b.verified=1 AND b.source='getSong'
        WHERE t.scope=? AND t.review=0""",
        (cmd.scope,),
    ):
        raw, current = json.loads(left), json.loads(right)
        if any(
            raw.get(k, "") != current.get(k, "")
            and quality.assessment(k, raw.get(k, ""), current.get(k, ""))["label"]
            in ("需要人工复核", "版本冲突")
            for k in rules.FIELDS
        ):
            conflicts += 1
    albums = investigation.albums(db, cmd.model_copy(update={"action": "albums"}))
    return dict(conflicts=conflicts, albums=albums["total"])
