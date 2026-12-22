"""按库读取当前资料、历史快照与统一任务。所有写入沿用 Catalog 的事务。"""

import json
import time
import unicodedata

from . import enrichment, matching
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


def freeze(db, task, sid, state):
    """和逐曲结果同事务保存扫描时的判断，不回填历史任务。"""
    row = db.execute(
        "SELECT t.* FROM tracks t JOIN tasks j ON j.scope=t.scope WHERE j.id=? AND sid=? AND review=0",
        (task, sid),
    ).fetchone()
    info = _project(db, row["scope"], row) if row else {}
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
    row = db.execute(
        "SELECT * FROM library_preferences WHERE scope=?", (scope,)
    ).fetchone()
    return dict(
        alias=row["alias"] if row else "",
        auto=bool(row and row["auto"]),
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
    return preferences(db, cmd.scope)


def finish_scan(db, task, status, error):
    """终态和自动派发请求原子提交，重复通知不重复入队。"""
    db.execute(
        "UPDATE tasks SET status=?,error=?,ended=? WHERE id=?",
        (status, error, int(time.time()), task),
    )
    row = db.execute("SELECT kind,options FROM tasks WHERE id=?", (task,)).fetchone()
    if (
        status in ("完成", "部分失败")
        and row[0] in ("full", "incremental")
        and json.loads(row[1]).get("autoFill")
    ):
        db.execute(
            "INSERT OR IGNORE INTO scan_dispatch(scan,state) VALUES(?,'等待')", (task,)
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
        "SELECT count(distinct track) FROM batch_items i JOIN tracks t ON i.track=t.id WHERE t.scope=? AND i.state='待复核' AND t.review=0",
        (scope,),
    ).fetchone()[0]
    recent = db.execute(
        """SELECT j.id,j.status,j.started,j.done,d.state dispatch,d.batch,(SELECT state FROM batches WHERE id=d.batch) fill,
    (SELECT count(*) FROM work WHERE task=j.id AND result='缺失') gaps,
    (SELECT count(*) FROM work WHERE task=j.id AND result='失败') failed,
    (SELECT count(*) FROM work WHERE task=j.id AND result IS NOT NULL) recorded
    FROM tasks j LEFT JOIN scan_dispatch d ON d.scan=j.id WHERE scope=? AND kind IN ('full','incremental') ORDER BY j.id DESC LIMIT 1""",
        (scope,),
    ).fetchone()
    return dict(
        preferences=preferences(db, scope),
        aliases=dict(db.execute("SELECT scope,alias FROM library_preferences")),
        metrics=[count, albums, gaps, pending],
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
    if cmd.action == "jobs":
        sql = """SELECT *, (state IN ('运行中','暂停','中断') OR coalesce(dispatch,'') IN ('等待','等待来源')) active FROM (
        SELECT 'scan' type,j.id,j.kind,j.status state,j.started,j.ended,j.done,d.state dispatch FROM tasks j LEFT JOIN scan_dispatch d ON d.scan=j.id WHERE scope=?
        UNION ALL SELECT 'batch',b.id,'补全',b.state,b.stamp,b.ended,(SELECT count(*) FROM batch_items WHERE batch=b.id AND state!='待执行'),NULL FROM batches b WHERE scope=?)
        WHERE (?='' OR type=?) AND (?='' OR active=?)"""
        return _page(
            db,
            cmd,
            sql,
            (
                scope,
                scope,
                cmd.source,
                cmd.source,
                cmd.stage,
                int(cmd.stage == "active"),
            ),
            "active DESC,started DESC,type,id DESC",
        )
    if cmd.action == "inbox":
        return _page(
            db,
            cmd,
            """SELECT * FROM (SELECT i.batch,t.sid,i.title,i.track,i.reason,i.fields,row_number() OVER(PARTITION BY track ORDER BY i.batch DESC) AS position FROM batch_items i JOIN tracks t ON t.id=i.track
        WHERE t.scope=? AND t.review=0 AND i.state='待复核' AND (?=0 OR batch=?) AND instr(lower(i.title||t.sid||i.reason),lower(?))
        AND (?='' OR EXISTS(SELECT 1 FROM json_each(i.fields) WHERE value=?))
        AND (?='' OR EXISTS(SELECT 1 FROM json_each(i.candidates) WHERE json_extract(value,'$.source')=?))
        AND (?='' OR instr(i.reason,?))) WHERE position=1""",
            (
                scope,
                cmd.tid,
                cmd.tid,
                cmd.q,
                cmd.missing,
                cmd.missing,
                cmd.source,
                cmd.source,
                cmd.stage,
                cmd.stage,
            ),
            "batch DESC,track",
        )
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
        "SELECT id,status,started,kind,done,ended FROM tasks WHERE id=? AND scope=?",
        (cmd.tid, scope),
    ).fetchone()
    if not task:
        raise Failure(404, "task_missing")
    result = "coalesce(w.result,case when w.state='待处理' then '待处理' else '历史未记录' end)"
    page = _page(
        db,
        cmd,
        f"""SELECT w.sid,w.state,w.result,w.frozen,i.gaps current,w.errors FROM work w
    LEFT JOIN tracks t ON t.sid=w.sid AND t.scope=? AND t.review=0 LEFT JOIN song_index i ON i.track=t.id
    WHERE w.task=? AND (?='' OR {result}=?) AND (?='' OR instr(lower(w.sid||coalesce(json_extract(w.frozen,'$.summary'),'')),lower(?)))
    AND (?='' OR EXISTS(SELECT 1 FROM json_each(w.frozen,'$.gaps') WHERE value=?))""",
        (scope, cmd.tid, cmd.stage, cmd.stage, cmd.q, cmd.q, cmd.missing, cmd.missing),
        "w.rowid",
    )
    for item in page["items"]:
        info = json.loads(item.pop("frozen") or "{}")
        item.update(
            summary=info.get("summary", {}),
            gaps=info.get("gaps"),
            current=json.loads(item["current"] or "null"),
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
    return dict(
        page,
        task=dict(task),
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
        counts=dict(
            db.execute(
                f"SELECT {result},count(*) FROM work w WHERE task=? GROUP BY 1",
                (cmd.tid,),
            )
        ),
        links=[
            dict(r)
            for r in db.execute(
                "SELECT b.id,b.state FROM scan_links l JOIN batches b ON b.id=l.batch WHERE l.scan=? AND b.scope=?",
                (cmd.tid, scope),
            )
        ],
    )
