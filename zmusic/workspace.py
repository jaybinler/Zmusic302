"""按库读取当前资料、历史快照与统一任务。所有写入沿用 Catalog 的事务。"""

import json
import time
import unicodedata

from . import enrichment, field_policy, matching, write_history
from .fill import ITEMS
from .settings import Failure
from .storage import digest

MIGRATION = (
    """
BEGIN;
CREATE TABLE scan_sequence(high INTEGER);
INSERT INTO scan_sequence SELECT coalesce((SELECT max(id) FROM tasks),0) WHERE NOT EXISTS(SELECT 1 FROM scan_sequence);
CREATE TABLE library_preferences(scope TEXT PRIMARY KEY,alias TEXT,auto INTEGER,fields TEXT);
ALTER TABLE tasks ADD COLUMN ended INTEGER;
ALTER TABLE work ADD COLUMN frozen TEXT;
ALTER TABLE work ADD COLUMN result TEXT;
ALTER TABLE batches ADD COLUMN ended INTEGER;
ALTER TABLE batch_items ADD COLUMN original TEXT;
ALTER TABLE batch_items ADD COLUMN resolved INTEGER;
CREATE TABLE request_keys(scope TEXT,kind TEXT,token TEXT,task INTEGER,PRIMARY KEY(scope,kind,token));
CREATE TRIGGER forget_request AFTER DELETE ON tasks BEGIN DELETE FROM request_keys WHERE task=old.id AND kind='scan'; END;
CREATE TABLE scan_dispatch(scan INTEGER PRIMARY KEY REFERENCES tasks ON DELETE CASCADE,state TEXT,batch INTEGER REFERENCES batches);
CREATE TABLE scan_links(scan INTEGER REFERENCES tasks ON DELETE CASCADE,batch INTEGER REFERENCES batches,PRIMARY KEY(scan,batch));
CREATE TABLE song_index(track INTEGER PRIMARY KEY REFERENCES tracks ON DELETE CASCADE,album_key TEXT,summary TEXT,gaps TEXT,unknowns TEXT);
CREATE INDEX album_group ON song_index(album_key);
CREATE INDEX scan_results ON work(task,result);
CREATE INDEX task_dates ON tasks(scope,started);
CREATE INDEX batch_dates ON batches(scope,stamp);
CREATE INDEX review_queue ON batch_items(state,track);
CREATE TRIGGER settle AFTER UPDATE OF state ON batches WHEN new.state IN ('完成','已取消')
BEGIN UPDATE batches SET ended=cast(strftime('%s','now') AS integer) WHERE id=new.id; END;
CREATE TRIGGER outcome AFTER UPDATE OF state ON batch_items WHEN new.state IN ('成功','待复核','失败','跳过','已取消')
BEGIN UPDATE batch_items SET original=new.state WHERE batch=new.batch AND track=new.track; END;
CREATE TRIGGER correction_change AFTER UPDATE ON corrections BEGIN
DELETE FROM song_index WHERE track IN (SELECT id FROM tracks WHERE scope=new.scope AND sid=new.sid); END;
CREATE TRIGGER run_change AFTER UPDATE ON correction_runs BEGIN
DELETE FROM song_index WHERE track IN (SELECT id FROM tracks WHERE scope=new.scope); END;
CREATE TRIGGER run_item AFTER INSERT ON run_items BEGIN
DELETE FROM song_index WHERE track IN (SELECT t.id FROM tracks t JOIN corrections c ON c.scope=t.scope AND c.sid=t.sid WHERE c.signature=new.signature); END;
"""
    + "".join(
        f"CREATE TRIGGER idx_{table}_{op} AFTER {op} ON {table} BEGIN DELETE FROM song_index WHERE track={ref}.{key}; END;\n"
        for table in (
            "tracks",
            "observations",
            "online_current",
            "field_locks",
            "assets",
            "covers",
        )
        for key in ["id" if table == "tracks" else "track"]
        for op, ref in (("INSERT", "new"), ("UPDATE", "new"), ("DELETE", "old"))
    )
    + "PRAGMA user_version=9; COMMIT;"
)


def migrate(db):
    """允许旧版备份中已存在部分新增表或列，迁移失败整体回滚。"""
    script = (
        MIGRATION.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ")
        .replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ")
        .replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ")
    )
    for line in script.splitlines():
        if line.startswith("ALTER TABLE"):
            _, _, table, _, _, column, _ = line.split()
            if db.execute(
                "SELECT 1 FROM pragma_table_info(?) WHERE name=?", (table, column)
            ).fetchone():
                script = script.replace(line, "")
    db.executescript(script)


def album_key(song):
    """优先使用稳定 ID，缺少 ID 时使用规范化名称和艺人。"""
    if song.get("albumId"):
        return digest("id", song["albumId"])
    values = [song.get("album", ""), song.get("albumArtist") or song.get("artist", "")]
    parts = [
        " ".join(unicodedata.normalize("NFKC", str(x)).casefold().split())
        for x in values
    ]
    return digest("name", *parts) if all(parts) else "unknown"


def _project(db, scope, row):
    snap = enrichment.snapshot(db, scope, row["sid"])
    local = snap["local"]
    summary = json.loads(row["summary"] or "{}")
    for key in (
        "title",
        "album",
        "artist",
        "albumArtist",
        "year",
        "track",
        "duration",
        "discNumber",
        "albumId",
    ):
        if local.get(key):
            summary[key] = local[key]
    gaps = []
    unknown = []
    for key, status in snap["needs"].items():
        if local.get(key) and key != "coverArt":
            continue
        if (
            key == "coverArt"
            and local.get(key)
            and (
                key in snap["current"]
                or key in snap["internal"]
                or key in snap["origins"]
            )
        ):
            continue
        if status == "仍需在线补全":
            gaps.append(key)
        elif status in ("未完全验证", "待核实"):
            unknown.append(key)
    db.execute(
        "INSERT OR REPLACE INTO song_index VALUES(?,?,?,?,?)",
        (
            row["id"],
            album_key(summary),
            json.dumps(summary, ensure_ascii=False),
            json.dumps(gaps),
            json.dumps(unknown),
        ),
    )
    return dict(
        summary=summary,
        gaps=gaps,
        unknown=unknown,
        version=snap["version"],
        locked=snap["locked"],
        identity=row["identity"],
    )


def sync(db, scope):
    """仅重算尚未索引或证据已变化的歌曲。"""
    for row in db.execute(
        "SELECT * FROM tracks t WHERE scope=? AND review=0 AND NOT EXISTS(SELECT 1 FROM song_index i WHERE i.track=t.id)",
        (scope,),
    ).fetchall():
        _project(db, scope, row)


def freeze(db, task, sid, state, change=""):
    """和逐曲结果同事务保存扫描时的判断，不回填历史任务。"""
    row = db.execute(
        "SELECT t.* FROM tracks t JOIN tasks j ON j.scope=t.scope WHERE j.id=? AND sid=? AND review=0",
        (task, sid),
    ).fetchone()
    info = _project(db, row["scope"], row) if row else {}
    if change:
        info["change"] = change
    result = (
        "未返回"
        if state == "未返回"
        else "失败"
        if state == "失败"
        else "缺失"
        if info.get("gaps")
        else "未核实"
        if not info or info["unknown"]
        else "完整"
    )
    db.execute(
        "UPDATE work SET frozen=?,result=? WHERE task=? AND sid=?",
        (json.dumps(info, ensure_ascii=False), result, task, sid),
    )


def previous(db, scope, kind, token):
    """在当前资料库和任务类型内查找相同提交，避免网络重试重复发起。"""
    if not token:
        return None
    row = db.execute(
        "SELECT task FROM request_keys WHERE scope=? AND kind=? AND token=?",
        (scope, kind, token),
    ).fetchone()
    return row[0] if row else None


def preferences(db, scope):
    """读取本库设置，来源开关仍为全局配置。"""
    from .providers import SOURCES

    row = db.execute(
        "SELECT * FROM library_preferences WHERE scope=?", (scope,)
    ).fetchone()
    return dict(
        sourceNames={key: entry[0] for key, entry in SOURCES.items()},
        mode=(
            db.execute("SELECT mode FROM fill_modes WHERE scope=?", (scope,)).fetchone()
            or ["smart"]
        )[0],
        alias=row["alias"] if row else "",
        auto=bool(row and row["auto"]),
        albumSearch=bool(
            db.execute(
                "SELECT 1 FROM album_preferences WHERE scope=? AND enabled=1", (scope,)
            ).fetchone()
        ),
        fields=json.loads(row["fields"]) if row else list(matching.FIELDS),
        sources=[
            s
            for (s,) in db.execute(
                "SELECT source FROM online_sources WHERE enabled=1 ORDER BY source"
            )
        ],
    )


def save(db, cmd):
    """仅持久化白名单字段与资料库显示名。"""
    if not cmd.scope or not cmd.fields or not set(cmd.fields) <= set(matching.FIELDS):
        raise Failure(400, "invalid_input")
    db.execute(
        "INSERT OR REPLACE INTO library_preferences VALUES(?,?,?,?)",
        (
            cmd.scope,
            cmd.name.strip(),
            cmd.auto_fill,
            json.dumps(sorted(set(cmd.fields))),
        ),
    )
    db.execute("INSERT OR REPLACE INTO fill_modes VALUES(?,?)", (cmd.scope, cmd.mode))
    db.execute(
        "INSERT OR REPLACE INTO album_preferences VALUES(?,?)",
        (cmd.scope, cmd.album_search),
    )
    return preferences(db, cmd.scope)


def finish_scan(db, task, status, error):
    """终态和自动派发请求原子提交，重复通知不重复入队。"""
    if db.execute("SELECT 1 FROM scan_dispatch WHERE scan=?", (task,)).fetchone():
        return
    db.execute(
        "UPDATE tasks SET status=?,error=?,ended=? WHERE id=?",
        (status, error, int(time.time()), task),
    )
    row = db.execute("SELECT kind,options FROM tasks WHERE id=?", (task,)).fetchone()
    if (
        status in ("已取消", "失败")
        and row[0] in ("full", "incremental")
        and not json.loads(row[1]).get("parent")
    ):
        db.execute(
            "UPDATE work SET state='未执行', result='未执行', frozen=NULL WHERE task=? AND state='待处理'",
            (task,),
        )
    if (
        status in ("完成", "部分失败")
        and row[0] in ("full", "incremental")
        and json.loads(row[1]).get("autoFill")
        and not json.loads(row[1]).get("parent")
    ):
        has_gaps = db.execute(
            "SELECT 1 FROM work WHERE task=? AND result='缺失' LIMIT 1", (task,)
        ).fetchone()
        db.execute(
            "INSERT OR IGNORE INTO scan_dispatch(scan,state) VALUES(?,?)",
            (task, "等待" if has_gaps else "无需补全"),
        )


def overview(db, scope, indexed=False):
    """返回本库去重计数和最近一次扫描。"""
    if not indexed:
        sync(db, scope)
    count, albums, gaps = db.execute(
        """SELECT count(*),count(distinct nullif(album_key,'unknown')),count(*) FILTER(WHERE gaps!='[]')
    FROM tracks t JOIN song_index i ON i.track=t.id WHERE scope=? AND review=0""",
        (scope,),
    ).fetchone()
    pending = db.execute(
        ITEMS
        + "SELECT count(distinct track) FROM live i JOIN tracks t ON i.track=t.id WHERE t.scope=? AND i.route='待复核' AND t.review=0",
        (scope,),
    ).fetchone()[0]
    recent = db.execute(
        """SELECT j.id,j.status,j.started,j.done,d.state dispatch,d.batch,(SELECT state FROM batches WHERE id=d.batch) fill,
    (SELECT count(*) FROM work WHERE task=j.id AND result='缺失') gaps,
    (SELECT count(*) FROM work WHERE task=j.id AND result='失败') failed,
    (SELECT count(*) FROM work WHERE task=j.id AND result IS NOT NULL) recorded
    FROM tasks j LEFT JOIN scan_dispatch d ON d.scan=j.id WHERE scope=? AND kind IN ('full','incremental') AND NOT EXISTS(SELECT 1 FROM retry_links WHERE task=j.id) ORDER BY j.id DESC LIMIT 1""",
        (scope,),
    ).fetchone()
    return dict(
        preferences=preferences(db, scope),
        lastEffectiveScan=db.execute(
            """SELECT max(j.id) FROM tasks j WHERE j.scope=?
            AND j.kind IN ('full','incremental') AND j.status IN ('完成','部分失败')
            AND NOT EXISTS(SELECT 1 FROM retry_links WHERE task=j.id)
            AND EXISTS(SELECT 1 FROM work WHERE task=j.id AND result IS NOT NULL)""",
            (scope,),
        ).fetchone()[0],
        aliases=dict(db.execute("SELECT scope,alias FROM library_preferences")),
        metrics=[count, albums, gaps, pending],
        policyPresets=field_policy.PRESETS,
        completeness=field_policy.completeness(db, scope),
        recent=dict(recent) if recent else None,
    )


def _page(db, cmd, sql, args, order):
    total = db.execute("SELECT count(*) FROM (" + sql + ")", args).fetchone()[0]
    return dict(
        total=total,
        items=[
            dict(r)
            for r in db.execute(
                sql + " ORDER BY " + order + " LIMIT 50 OFFSET ?",
                (*args, 50 * cmd.page),
            )
        ],
    )


def _queue(db):
    """按扫描结束顺序计算可执行队列，缺少授权的请求不阻塞其他库。"""
    enabled = {
        r[0] for r in db.execute("SELECT source FROM online_sources WHERE enabled=1")
    }
    queue = {}
    position = 0
    for (
        scan,
        raw,
    ) in db.execute("""SELECT d.scan,json_extract(t.options,'$.sources') FROM scan_dispatch d
        JOIN tasks t ON t.id=d.scan WHERE d.state IN ('等待','等待来源') ORDER BY t.ended,d.scan"""):
        sources = set(json.loads(raw or "[]"))
        missing = sorted(sources - enabled)
        if not missing and sources - {"caa"}:
            position += 1
            queue[scan] = (position, [])
        else:
            queue[scan] = (0, missing)
    return queue


def _fill_progress(db, scope, scan):
    """逐批汇总执行结果，复用的历史批次按整批展示，不累加成扫描曲数。"""
    records = []
    for bid, state, reason, automatic in db.execute(
        """SELECT b.id,b.state,b.reason,d.batch=b.id FROM scan_links l
        JOIN batches b ON b.id=l.batch LEFT JOIN scan_dispatch d ON d.scan=l.scan
        WHERE l.scan=? AND b.scope=? ORDER BY b.id DESC""",
        (scan, scope),
    ):
        counts = dict(
            db.execute(
                ITEMS + "SELECT route,count(*) FROM live WHERE batch=? GROUP BY route",
                (bid,),
            )
        )
        total = sum(counts.values())
        done = total - counts.get("待执行", 0) - counts.get("已取消", 0)
        records.append(
            dict(
                id=bid,
                state=state,
                reason=reason,
                automatic=bool(automatic),
                counts=counts,
                total=total,
                done=done,
            )
        )
    return records


def query(db, cmd):
    """所有明细按库和任务联合校验，分页只返回展示字段。"""
    scope = cmd.scope
    if not scope:
        raise Failure(400, "invalid_input")
    if cmd.action == "cancelDispatch":
        if not db.execute(
            "UPDATE scan_dispatch SET state='已取消' WHERE state IN ('等待','等待来源') AND scan=? AND scan IN (SELECT id FROM tasks WHERE scope=?)",
            (cmd.tid, scope),
        ).rowcount:
            raise Failure(409, "selection_changed")
        return {"ok": True}
    if cmd.action == "preferences":
        return save(db, cmd)
    if cmd.action == "compareScan":
        return compare_scan(db, cmd)
    if cmd.action == "jobs":
        extra = write_history.attach(db) if cmd.source not in ("scan", "batch") else ""
        sql = (
            """SELECT *, (state IN ('运行中','暂停','中断','running','paused') OR coalesce(dispatch,'') IN ('等待','等待来源')) active FROM (
        SELECT 'scan' type,j.id,j.kind,j.status state,j.started,j.ended,j.done,d.state dispatch FROM tasks j LEFT JOIN scan_dispatch d ON d.scan=j.id WHERE scope=?
        UNION ALL SELECT 'batch',b.id,'补全',b.state,b.stamp,b.ended,(SELECT count(*) FROM batch_items WHERE batch=b.id AND state NOT IN ('待执行','已取消')),NULL FROM batches b WHERE scope=?"""
            + extra
            + """)
        WHERE (?='' OR type=? OR (type='writeJob' AND kind=?)) AND (?='' OR active=?)"""
        )
        page = _page(
            db,
            cmd,
            sql,
            (
                scope,
                scope,
                *((scope,) if extra else ()),
                cmd.source,
                cmd.source,
                cmd.source,
                cmd.stage,
                int(cmd.stage == "active"),
            ),
            "active DESC,started DESC,type,id DESC",
        )
        queue = _queue(db)
        for item in page["items"]:
            if item["type"] == "writeJob":
                write_history.summary(db, item)
                continue
            task_summary(db, item)
            if item["type"] == "scan" and item["id"] in queue:
                item["position"], item["missingSources"] = queue[item["id"]]
        return page
    if cmd.action == "inboxCounts":
        from .followup import counts

        return counts(db, cmd)
    if cmd.action == "inbox":
        page = _page(
            db,
            cmd,
            ITEMS
            + """SELECT * FROM (SELECT i.batch,t.sid,i.title,i.track,i.reason,i.state,
        json_extract(t.summary,'$.artist') artist,coalesce(i.remaining,i.fields) fields,
        row_number() OVER(PARTITION BY track,case when i.state='已复核' then i.batch end ORDER BY i.batch DESC) AS position
        FROM live i JOIN tracks t ON t.id=i.track JOIN batches b ON b.id=i.batch
        WHERE t.scope=? AND b.scope=t.scope AND t.review=0 AND i.route=? AND (?=0 OR i.batch=?)
        AND instr(lower(i.title||t.sid||coalesce(json_extract(t.summary,'$.artist'),'')),lower(?))
        AND (?='' OR EXISTS(SELECT 1 FROM json_each(CASE WHEN i.state='已复核' THEN i.fields ELSE coalesce(i.remaining,i.fields) END) WHERE value=?))
        AND NOT EXISTS (SELECT 1 FROM json_each(?) wanted WHERE wanted.value NOT IN (SELECT value FROM json_each(CASE WHEN i.state='已复核' THEN i.fields ELSE coalesce(i.remaining,i.fields) END)))
        AND ((?='' AND ?=0) OR EXISTS(SELECT 1 FROM json_each(i.candidates) WHERE
            (?='' OR json_extract(value,'$.source')=?) AND coalesce(json_extract(value,'$.score'),0)>=?))
        AND (?='' OR instr(i.reason,?))) WHERE position=1""",
            (
                scope,
                "已复核" if cmd.completed else cmd.queue,
                cmd.tid,
                cmd.tid,
                cmd.q,
                cmd.missing,
                cmd.missing,
                json.dumps(cmd.required_fields),
                cmd.source,
                cmd.score,
                cmd.source,
                cmd.source,
                cmd.score,
                cmd.stage,
                cmd.stage,
            ),
            "batch DESC,track",
        )
        page["batches"] = [
            r[0]
            for r in db.execute(
                """SELECT b.id FROM batches b
            WHERE b.scope=? AND EXISTS(SELECT 1 FROM batch_items i WHERE i.batch=b.id AND state IN ('待复核','已复核'))
            ORDER BY b.id DESC""",
                (scope,),
            )
        ]
        for item in page["items"]:
            item["remaining"] = json.loads(item["fields"])
        return page
    sync(db, scope)
    if cmd.action == "albumList":
        page = _page(
            db,
            cmd,
            """SELECT album_key key,min(json_extract(i.summary,'$.album')) album,min(coalesce(json_extract(i.summary,'$.albumArtist'),json_extract(i.summary,'$.artist'))) artist,
        min(json_extract(i.summary,'$.year')) year,count(*) songs,sum(gaps!='[]') gaps FROM tracks t JOIN song_index i ON t.id=i.track
        WHERE t.scope=? AND t.review=0 GROUP BY album_key HAVING max(instr(lower(i.summary),lower(?)))""",
            (scope, cmd.q),
            "album,key",
        )
        for album in page["items"]:
            if album["key"] == "unknown":
                continue
            image = db.execute(
                """SELECT coalesce(c.preview,a.preview) FROM song_index i JOIN tracks t ON i.track=t.id
                LEFT JOIN covers c ON c.track=t.id LEFT JOIN assets a ON a.track=t.id
                WHERE t.scope=? AND i.album_key=? AND coalesce(c.preview,a.preview) LIKE 'data:image/%' AND length(coalesce(c.preview,a.preview))<=65536 LIMIT 1""",
                (scope, album["key"]),
            ).fetchone()
            if image:
                album["cover"] = image[0]
        return page
    task = db.execute(
        "SELECT id,status,started,kind,done,ended,error,bytes,options FROM tasks WHERE id=? AND scope=?",
        (cmd.tid, scope),
    ).fetchone()
    if not task:
        raise Failure(404, "task_missing")
    task = dict(task)
    options = json.loads(task.pop("options") or "{}")
    task.update(
        auto=bool(options.get("autoFill")),
        planned=options.get("count") or None,
        scopeName=options.get("range", ""),
        sources=options.get("sources", []),
    )
    task["restartable"] = can_restart(db, task, options)
    result = "coalesce(w.result,case when w.state='待处理' then '待处理' else '历史未记录' end)"
    delta = "CASE WHEN w.state='跳过' THEN '未变化' WHEN w.result IS NOT NULL THEN json_extract(w.frozen,'$.change') END"
    if task["kind"] != "incremental":
        delta = "NULL"
    conditions, args = ["w.task=?"], [cmd.tid]
    if cmd.change:
        conditions.append(f"{delta}=?")
        args.append(cmd.change)
    if cmd.stage:
        conditions.append(f"{result}=?")
        args.append(cmd.stage)
    if cmd.q:
        conditions.append(
            "instr(lower(w.sid||coalesce(json_extract(w.frozen,'$.summary'),'')),lower(?))"
        )
        args.append(cmd.q)
    if cmd.missing:
        conditions.append(
            "EXISTS(SELECT 1 FROM json_each(w.frozen,'$.gaps') WHERE value=?)"
        )
        args.append(cmd.missing)
    where = " AND ".join(conditions)
    counts, changes, progress = {}, {}, {}
    for fmt, state, label, change, n, audio, extra in db.execute(
        f"""SELECT fmt,state,{result},{delta},count(*),sum(audio),sum(extra)
            FROM work w WHERE task=? GROUP BY 1,2,3,4""",
        (cmd.tid,),
    ):
        counts[label] = counts.get(label, 0) + n
        if change:
            changes[change] = changes.get(change, 0) + n
        entry = progress.setdefault(
            (fmt, state), dict(fmt=fmt, state=state, n=0, audio=0, extra=0)
        )
        entry["n"] += n
        entry["audio"] += audio or 0
        entry["extra"] += extra or 0
    task["progress"] = list(progress.values())
    total = sum(counts.values())
    if len(conditions) > 1:
        total = db.execute(
            f"SELECT count(*) FROM work w WHERE {where}", args
        ).fetchone()[0]
    # 先分页，只有可见的歌曲需要关联当前资料。
    rows = db.execute(
        f"""SELECT w.sid,w.state,w.result,w.frozen,i.gaps current,i.unknowns currentUnknown,w.errors
        FROM (SELECT rowid pos,sid,state,result,frozen,errors FROM work w WHERE {where}
              ORDER BY w.rowid LIMIT 50 OFFSET ?) w
        LEFT JOIN tracks t ON t.sid=w.sid AND t.scope=? AND t.review=0
        LEFT JOIN song_index i ON i.track=t.id ORDER BY w.pos""",
        (*args, 50 * cmd.page, scope),
    )
    page = dict(total=total, items=[dict(row) for row in rows])
    for item in page["items"]:
        info = json.loads(item.pop("frozen") or "{}")
        item.update(
            change="未变化"
            if item["state"] == "跳过"
            else info.get("change", "")
            if item["result"]
            else "",
            dispatchNote=info.get("dispatchNote", ""),
            summary=info.get("summary", {}),
            gaps=info.get("gaps"),
            current=json.loads(item["current"] or "null"),
            currentUnknown=json.loads(item["currentUnknown"] or "null"),
            locked=info.get("locked", []),
            unknown=info.get("unknown", []),
            destinations=[
                dict(r)
                for r in db.execute(
                    """SELECT b.id,i.state,i.reason FROM scan_links l JOIN batches b ON b.id=l.batch
            JOIN batch_items i ON i.batch=b.id JOIN tracks t ON t.id=i.track WHERE l.scan=? AND b.scope=? AND t.scope=b.scope AND t.sid=?""",
                    (cmd.tid, scope, item["sid"]),
                )
            ],
        )
    dispatch = db.execute(
        "SELECT state FROM scan_dispatch WHERE scan=?", (cmd.tid,)
    ).fetchone()
    position, missing_sources = (
        _queue(db).get(cmd.tid, (0, []))
        if dispatch and dispatch[0] in ("等待", "等待来源")
        else (0, [])
    )
    return dict(
        page,
        position=position,
        missingSources=missing_sources,
        skipCounts=options.get("skipCounts", {}),
        targetFields=options.get("fields", []),
        fillProgress=_fill_progress(db, scope, cmd.tid),
        task=task,
        changes=changes,
        parent=db.execute(
            "SELECT (SELECT parent FROM retry_links WHERE task=?)", (cmd.tid,)
        ).fetchone()[0],
        retries=[
            r[0]
            for r in db.execute(
                "SELECT task FROM retry_links WHERE parent=?", (cmd.tid,)
            )
        ],
        dispatch=dispatch[0] if dispatch else "",
        counts=counts,
        links=[
            dict(r)
            for r in db.execute(
                "SELECT b.id,b.state FROM scan_links l JOIN batches b ON b.id=l.batch WHERE l.scan=? AND b.scope=?",
                (cmd.tid, scope),
            )
        ],
    )


def can_restart(db, task, options):
    """仅对可恢复的中断枚举或有剩余曲目的专项任务提供续扫。"""
    if task["kind"] in ("full", "incremental") and not options.get("parent"):
        return task["status"] == "中断"
    return task["status"] in ("中断", "失败", "已取消") and bool(
        db.execute(
            "SELECT 1 FROM work WHERE task=? AND state='待处理' LIMIT 1", (task["id"],)
        ).fetchone()
    )


def task_summary(db, item):
    """仅汇总当前页的任务，不装载原始证据、候选和资源正文。"""
    tid = item["id"]
    if item["type"] == "scan":
        row = db.execute(
            "SELECT options,error FROM tasks WHERE id=?", (tid,)
        ).fetchone()
        opts = json.loads(row[0] or "{}")
        counts = dict(
            db.execute(
                "SELECT coalesce(result,case when state='待处理' then '待处理' else '历史未记录' end),count(*) FROM work WHERE task=? GROUP BY 1",
                (tid,),
            )
        )
        item.update(
            planned=opts.get("count") or None,
            reason=row[1],
            origin="重试扫描 #" + str(opts["parent"])
            if opts.get("parent")
            else opts.get("range", ""),
            counts=counts,
        )
    else:
        row = db.execute(
            "SELECT options,reason FROM batches WHERE id=?", (tid,)
        ).fetchone()
        opts = json.loads(row[0])
        counts = dict(
            db.execute(
                ITEMS + "SELECT route,count(*) FROM live WHERE batch=? GROUP BY route",
                (tid,),
            )
        )
        origin = "手动创建"
        if opts.get("retryOf"):
            origin = f"重试补全 #{opts['retryOf']}"
        elif opts.get("parent"):
            origin = f"重评补全 #{opts['parent']}"
        elif opts.get("scan"):
            origin = (
                "自动" if opts.get("dispatch") else "手动"
            ) + f" · 扫描 #{opts['scan']}"
        item.update(
            planned=sum(counts.values()),
            done=sum(v for k, v in counts.items() if k not in ("已取消", "待执行")),
            reason=row[1],
            origin=origin,
            counts=counts,
        )


def _display(info, key):
    if not info.get("summary") and "gaps" not in info:
        return "未记录"
    if key in info.get("gaps", []):
        return "缺失"
    if key in info.get("unknown", []):
        return "未核实"
    if key in ("coverArt", "lyrics"):
        return "已有"
    return info.get("summary", {}).get(key) or "未记录"


def compare_scan(db, cmd):
    """按任务、库与歌曲联合校验，仅向详情返回可展示字段及当前来源。"""
    row = db.execute(
        """SELECT w.frozen,t.id,t.identity FROM work w JOIN tasks j ON j.id=w.task
        LEFT JOIN tracks t ON t.sid=w.sid AND t.scope=j.scope AND t.review=0
        WHERE j.scope=? AND j.id=? AND w.sid=?""",
        (cmd.scope, cmd.tid, cmd.sid),
    ).fetchone()
    if not row:
        raise Failure(404, "task_missing")
    old = json.loads(row["frozen"] or "{}")
    current = {}
    origins = {}
    if row["id"] and (not old.get("identity") or old["identity"] == row["identity"]):
        sync(db, cmd.scope)
        cached = db.execute(
            "SELECT summary,gaps,unknowns FROM song_index WHERE track=?", (row["id"],)
        ).fetchone()
        snap = enrichment.snapshot(db, cmd.scope, cmd.sid)
        current = dict(
            summary=json.loads(cached[0]),
            gaps=json.loads(cached[1]),
            unknown=json.loads(cached[2]),
            locked=snap["locked"],
        )
        for key in ("title", "duration", *matching.FIELDS):
            if snap["origins"].get(key):
                origins[key] = snap["origins"][key]
            elif snap["detail"].get(key) and key not in ("coverArt", "lyrics"):
                origins[key] = "极音乐"
            elif snap["raw"].get(key):
                origins[key] = "原曲"
            elif _display(current, key) == "已有":
                origins[key] = "已核实资源"
            elif current["summary"].get(key) and key not in ("coverArt", "lyrics"):
                origins[key] = "库内摘要"
    return {
        "available": bool(current),
        "items": [
            dict(
                field=k,
                before=_display(old, k),
                now=_display(current, k),
                source=origins.get(k, ""),
                locked=k in current.get("locked", []),
            )
            for k in ("title", "duration", *matching.FIELDS)
        ],
    }
