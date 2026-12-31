"""资料库独立连接。所有调用在工作线程串行执行。"""

import json
import sqlite3
import threading
import time
from contextlib import closing

from .rules import validity as quality  # noqa: F401 - public compatibility alias
from .settings import Failure
from .storage import digest

FIELDS = (
    "title",
    "artist",
    "album",
    "albumId",
    "coverArt",
    "duration",
    "albumArtist",
    "discNumber",
    "track",
    "year",
    "lyrics",
)
SOURCES = ("原曲", "极音乐界面", "search3", "getSong", "网关搜索", "网关详情", "音流")
SCHEMA = """
BEGIN;
CREATE TABLE tracks(id INTEGER PRIMARY KEY,scope TEXT NOT NULL,sid TEXT NOT NULL,identity TEXT,review INTEGER DEFAULT 0,seen TEXT,updated INTEGER,summary TEXT, UNIQUE(scope,sid));
CREATE TABLE observations(track INTEGER REFERENCES tracks,source TEXT,value TEXT,updated INTEGER,PRIMARY KEY(track,source));
CREATE TABLE assets(track INTEGER PRIMARY KEY REFERENCES tracks,preview TEXT);
CREATE TABLE artists(id TEXT PRIMARY KEY,name TEXT);
CREATE TABLE albums(id TEXT PRIMARY KEY,name TEXT);
CREATE TABLE credits(track INTEGER REFERENCES tracks,artist TEXT REFERENCES artists,album TEXT REFERENCES albums,role TEXT,PRIMARY KEY(track,role));
CREATE TABLE tasks(id INTEGER PRIMARY KEY,scope TEXT,kind TEXT,status TEXT,started INTEGER,done INTEGER DEFAULT 0,bytes INTEGER DEFAULT 0,error TEXT DEFAULT '');
CREATE TABLE failures(task INTEGER REFERENCES tasks,sid TEXT,reason TEXT);
CREATE INDEX failure_task ON failures(task);
PRAGMA user_version=1;
COMMIT;
"""


MIGRATE_2 = """
BEGIN;
ALTER TABLE observations ADD COLUMN verified INTEGER NOT NULL DEFAULT 1;
CREATE INDEX tasks_scope ON tasks(scope,id);
PRAGMA user_version=2;
COMMIT;
"""


MIGRATE_3 = """
BEGIN;
ALTER TABLE tasks ADD COLUMN options TEXT DEFAULT '{}';
CREATE TABLE work(task INTEGER REFERENCES tasks, sid TEXT, state TEXT DEFAULT '待处理',fmt TEXT DEFAULT '-', audio INTEGER DEFAULT 0, extra INTEGER DEFAULT 0, evidence TEXT DEFAULT '{}',errors TEXT DEFAULT '{}',stamp INTEGER,PRIMARY KEY(task,sid));
CREATE TABLE decisions(track INTEGER REFERENCES tracks, target TEXT REFERENCES albums, accepted INTEGER, PRIMARY KEY(track,target));
CREATE INDEX work_sid ON work(sid,task);
PRAGMA user_version=3;
COMMIT;
"""


def clean(song):
    """筛除路径、凭据、直链和非标量属性。"""
    data = {}
    for key in (*FIELDS, "artistId"):
        value = song.get(key)
        if (
            type(value) in (str, int, float)
            and str(value).strip()
            and "://" not in str(value)
        ):
            data[key] = str(value).strip()[: 32000 if key == "lyrics" else 512]
    from .identifiers import extract

    data.update(extract(song))
    path = str(song.get("path") or "").replace(chr(92), "/")
    if path and not any(x in path for x in ("://", "?", "=")):
        from .field_policy import marker

        if hint := marker("/".join(path.split("/")[-2:])):
            data["discHint"] = hint
    return data


def compare(values):
    """搜索与详情分支独立比较，跳过无证据或不适用的字段。"""
    rows = []
    for field in FIELDS:
        cells = {}
        for source in SOURCES:
            if source not in values:
                continue
            v = values[source]
            if source == "原曲" and (
                field == "albumId" or field == "duration" and field not in v
            ):
                continue
            if field == "lyrics" and source not in ("原曲", "极音乐界面", "音流"):
                continue
            if source in ("极音乐界面", "音流") and field not in v:
                continue
            cells[source] = v.get(field, "")
        diffs = []
        for branch in (("search3", "网关搜索"), ("getSong", "网关详情")):
            prev = None
            for source in ("原曲", "极音乐界面", *branch, "音流"):
                if source not in cells:
                    continue
                value = cells[source]
                if field == "coverArt" and value:
                    value = "有"
                if prev is not None and prev != value:
                    if source not in diffs:
                        diffs.append(source)
                    break
                prev = value
        rows.append({"field": field, "cells": cells, "first": diffs})
    return rows


def _index_dir(db, scope, tid, value):
    if value.get("path"):
        path = str(value["path"]).replace("\\", "/")
        folder, sep, _ = path.rpartition("/")
        if sep and "://" not in path and "?" not in path and "=" not in path:
            db.execute(
                "INSERT OR REPLACE INTO track_dirs VALUES(?,?,?)",
                (
                    tid,
                    digest(scope, folder),
                    folder.rsplit("/", 1)[-1][:120] or "根目录",
                ),
            )


def _put(db, scope, sid, source, value, identity=None, seen=None):
    now = int(time.time())
    row = db.execute(
        "SELECT * FROM tracks WHERE scope=? AND sid=?", (scope, sid)
    ).fetchone()
    if row and identity and row["identity"] and identity != row["identity"]:
        db.execute("UPDATE tracks SET review=1 WHERE id=?", (row["id"],))
        return False
    db.execute(
        """INSERT INTO tracks(scope,sid,identity,seen,updated,summary) VALUES(?,?,?,?,?,'{}')
    ON CONFLICT(scope,sid) DO UPDATE SET identity=coalesce(identity,excluded.identity),seen=coalesce(excluded.seen,seen),updated=excluded.updated""",
        (scope, sid, identity, seen, now),
    )
    tid = db.execute(
        "SELECT id FROM tracks WHERE scope=? AND sid=?", (scope, sid)
    ).fetchone()[0]
    if source in ("getSong", "search3", "浏览", "网关详情", "网关搜索") and value.get(
        "path"
    ):
        _index_dir(db, scope, tid, value)
        path, size = value["path"], value.get("size")
        if (
            isinstance(path, str)
            and type(size) is int
            and size > 0
            and digest(path, str(size)) == identity
        ):
            db.execute(
                "CREATE TABLE IF NOT EXISTS track_case_keys(track INTEGER PRIMARY KEY, identity TEXT NOT NULL, folded TEXT NOT NULL)"
            )
            db.execute(
                "INSERT OR REPLACE INTO track_case_keys VALUES(?,?,?)",
                (tid, identity, digest(path.casefold(), str(size))),
            )
    if source == "原曲":
        db.execute("DELETE FROM assets WHERE track=?", (tid,))
        if value.get("preview"):
            db.execute("INSERT INTO assets VALUES(?,?)", (tid, value["preview"]))
    data = (
        clean(value)
        if source not in ("资源", "歌词指纹", "标签证据", "搜索证据")
        else value
    )
    if source in ("音流", "极音乐界面"):
        data.update({k: "" for k, v in value.items() if not v})
    db.execute(
        "INSERT OR REPLACE INTO observations VALUES(?,?,?,?,1)",
        (tid, source, json.dumps(data, ensure_ascii=False), now),
    )
    if source not in ("getSong", "search3", "浏览", "原曲"):
        return True
    by_source = {
        s: json.loads(v)
        for s, v in db.execute(
            "SELECT source,value FROM observations WHERE track=? AND verified=1", (tid,)
        )
    }
    summary = {}
    for s in ("原曲", "浏览", "search3", "getSong"):
        summary.update(by_source.get(s, {}))
    if summary.get("lyrics"):
        summary["lyrics"] = "有"
    db.execute(
        "UPDATE tracks SET summary=? WHERE id=?",
        (json.dumps(summary, ensure_ascii=False), tid),
    )
    db.execute("DELETE FROM credits WHERE track=?", (tid,))
    album = None
    if summary.get("album"):
        album = digest(scope, "album", summary.get("albumId") or ("track", sid))
        choice = db.execute(
            "SELECT target FROM decisions JOIN albums ON albums.id=target WHERE track=? AND accepted=1 AND name=?",
            (tid, summary["album"]),
        ).fetchone()
        if choice and not summary.get("albumId"):
            album = choice[0]
        db.execute(
            "INSERT OR IGNORE INTO albums VALUES(?,?)", (album, summary["album"])
        )
    for role in ("artist", "albumArtist"):
        artist = None
        if summary.get(role):
            artist = digest(
                scope,
                "artist",
                summary.get("artistId")
                if role == "artist" and summary.get("artistId")
                else ("name", summary[role]),
            )
            db.execute(
                "INSERT OR IGNORE INTO artists VALUES(?,?)", (artist, summary[role])
            )
        if artist or album and role == "artist":
            db.execute(
                "INSERT INTO credits VALUES(?,?,?,?)", (tid, artist, album, role)
            )
    return True


def _check(db):
    if (
        db.execute("PRAGMA user_version").fetchone()[0]
        not in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16)
        or db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        or db.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise Failure(409, "invalid_library")
    for name in (
        "tracks",
        "observations",
        "credits",
        "albums",
        "artists",
        "assets",
        "tasks",
        "failures",
    ):
        db.execute(f"SELECT 1 FROM {name} LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 16:
        db.execute("SELECT scope,levels FROM field_policies LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 15:
        db.execute("SELECT batch,track,counters FROM fill_stats LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 14:
        db.execute("SELECT state FROM trials LIMIT 1")
        db.execute("SELECT sample,result FROM trial_items LIMIT 1")
        db.execute("SELECT songs,result FROM trial_albums LIMIT 1")
        db.execute("SELECT verdict FROM trial_checks LIMIT 1")
        db.execute("SELECT expires FROM recognition_cache LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 13:
        db.execute("SELECT source,until,code FROM source_health LIMIT 1")
        db.execute("SELECT scope,enabled FROM album_preferences LIMIT 1")
        db.execute("SELECT batch,track,parent FROM fill_links LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 12:
        db.execute(
            "SELECT problems,errors,calls,retry,due FROM fill_diagnostics LIMIT 1"
        )
    if db.execute("PRAGMA user_version").fetchone()[0] >= 11:
        db.execute("SELECT route,network,parent FROM fill_metrics LIMIT 1")
        db.execute("SELECT mode FROM fill_modes LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 10:
        db.execute("SELECT field,decision,version FROM review_log LIMIT 1")
        db.execute("SELECT remaining FROM batch_items LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 9:
        for name in (
            "library_preferences",
            "scan_dispatch",
            "scan_links",
            "song_index",
            "scan_sequence",
            "request_keys",
        ):
            db.execute(f"SELECT 1 FROM {name} LIMIT 1")
        db.execute("SELECT result,frozen FROM work LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 8:
        for name in (
            "batches",
            "batch_items",
            "batch_events",
            "field_locks",
            "track_dirs",
        ):
            db.execute(f"SELECT 1 FROM {name} LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 7:
        for name in (
            "online_events",
            "online_current",
            "online_resources",
            "online_sources",
        ):
            db.execute(f"SELECT 1 FROM {name} LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 6:
        db.execute("SELECT 1 FROM correction_history LIMIT 1")
    if db.execute("PRAGMA user_version").fetchone()[0] >= 5:
        for name in ("correction_runs", "corrections", "run_items"):
            db.execute(f"SELECT 1 FROM {name} LIMIT 1")


class Catalog:
    """独立文件与互斥锁，故障不影响主数据库。"""

    def __init__(self, folder):
        self.path = folder / "library.db"
        self.lock = threading.Lock()
        self.started = False

    def run(self, fn, *args):
        """每次操作一个短事务，备份恢复与写入互斥。"""
        with self.lock:
            if self.path.is_symlink():
                raise Failure(409, "invalid_library")
            with closing(sqlite3.connect(self.path, timeout=1, uri=True)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15):
                    self.maintain(db, "backup", "")
                if version == 0:
                    db.executescript(SCHEMA)
                    version = 1
                if version == 1:
                    db.executescript(MIGRATE_2)
                    version = 2
                if version == 2:
                    db.executescript(MIGRATE_3)
                    version = 3
                if version == 3:
                    from .audit import MIGRATION

                    db.executescript(MIGRATION)
                    version = 4
                if version == 4:
                    from .review import MIGRATION as upgrade

                    db.executescript(upgrade)
                    version = 5
                if version == 5:
                    db.executescript("""BEGIN;
                    ALTER TABLE corrections ADD COLUMN evidence_hash TEXT;
                    CREATE TABLE correction_history(id INTEGER PRIMARY KEY,scope TEXT NOT NULL,prior INTEGER REFERENCES correction_runs,run INTEGER REFERENCES correction_runs);
                    PRAGMA user_version=6;
                    COMMIT;""")
                    version = 6
                if version == 6:
                    from .enrichment import MIGRATION as online_upgrade

                    db.executescript(online_upgrade)
                    version = 7
                if version == 7:
                    from .batch_store import MIGRATION as batch_upgrade

                    db.executescript(batch_upgrade)
                    version = 8
                if version == 8:
                    from .workspace import migrate

                    migrate(db)
                    version = 9
                if version == 9:
                    from .followup import migrate

                    migrate(db)
                    version = 10
                if version == 10:
                    from .fill import MIGRATION as upgrade_fill

                    db.executescript(upgrade_fill)
                    version = 11
                if version == 11:
                    from .diagnosis import MIGRATION as upgrade_diagnosis

                    db.executescript(upgrade_diagnosis)
                    version = 12
                if version == 12:
                    from .series import MIGRATION as upgrade_series

                    db.executescript(upgrade_series)
                    version = 13
                if version == 13:
                    from .validation import MIGRATION

                    db.executescript(MIGRATION)
                    version = 14
                if version == 14:
                    from .fill_stats import MIGRATION as upgrade_stats

                    db.executescript(upgrade_stats)
                    version = 15
                if version == 15:
                    from .field_policy import MIGRATION as upgrade_policy

                    db.executescript(upgrade_policy)
                elif version != 16:
                    raise Failure(409, "invalid_library")
                if not self.started:
                    db.execute("UPDATE trials SET state='中断' WHERE state='运行中'")
                    db.execute("UPDATE batches SET state='中断' WHERE state='运行中'")
                    db.execute(
                        "UPDATE tasks SET status='中断' WHERE status IN ('运行中','暂停')"
                    )
                    db.commit()
                    self.started = True
                return fn(db, *args)

    def maintain(self, db, action, name):
        """通过 SQLite 在线备份 API 保存一致副本，恢复前先备份。"""
        if action == "check":
            _check(db)
            return {"ok": True}
        folder = self.path.parent.absolute()
        if action == "restore":
            source = folder / name
            if source.is_symlink() or source not in folder.glob("library-*.bak"):
                raise Failure(404, "backup_missing")
            with closing(
                sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)
            ) as old:
                _check(old)
                self.maintain(db, "backup", "")
                old.backup(db)
            self.started = False
            return {"ok": True}
        dest = folder / f"library-{time.time_ns()}.bak"
        dest.touch(mode=0o600, exist_ok=False)
        try:
            with closing(sqlite3.connect(dest)) as out:
                db.backup(out)
                _check(out)
        except Exception:
            dest.unlink(missing_ok=True)
            raise
        return {"backup": dest.name}

    def overview(
        self,
        db,
        scope,
        q,
        missing,
        review,
        page,
        source="",
        select_all=False,
        album_key="",
        gaps_only=False,
    ):
        """分页只读取摘要，避免将封面和歌词载入列表。"""
        scopes = [
            r[0]
            for r in db.execute(
                "SELECT scope FROM tracks UNION SELECT scope FROM tasks ORDER BY scope"
            )
        ]
        scope = scope or next(iter(scopes), "")
        from . import workspace

        workspace.sync(db, scope)
        where = "t.scope=?"
        args = [scope]
        if q:
            where += " AND instr(lower(t.sid||' '||coalesce(json_extract(coalesce(i.summary,t.summary),'$.title'),'')||' '||coalesce(json_extract(coalesce(i.summary,t.summary),'$.artist'),'')||' '||coalesce(json_extract(coalesce(i.summary,t.summary),'$.album'),'')),lower(?))"
            args.append(q)
        if review:
            where += " AND t.review=1"
        if missing and source:
            if (
                missing == "lyrics"
                and source != "原曲"
                or source == "原曲"
                and missing in ("albumId", "duration")
            ):
                where += " AND 0"
            where += " AND EXISTS(SELECT 1 FROM observations o WHERE o.track=t.id AND o.verified=1 AND o.source=? AND json_extract(o.value,'$.'||?) IS NULL)"
            args.extend([source, missing])
        elif missing:
            where += " AND EXISTS(SELECT 1 FROM json_each(i.gaps) WHERE value=?)"
            args.append(missing)
        if gaps_only:
            where += " AND i.gaps!='[]'"
        if album_key:
            where += " AND i.album_key=?"
            args.append(album_key)
        relation = "tracks t LEFT JOIN song_index i ON i.track=t.id WHERE " + where
        if select_all:
            return [
                r[0]
                for r in db.execute(
                    f"SELECT sid FROM {relation} AND review=0 ORDER BY id",
                    args,
                )
            ]
        order = (
            "id DESC"
            if not album_key
            else "cast(json_extract(i.summary,'$.discNumber') as integer), cast(json_extract(i.summary,'$.track') as integer),json_extract(i.summary,'$.title'),id"
        )
        rows = [
            dict(r)
            for r in db.execute(
                f"SELECT id,sid,coalesce(i.summary,t.summary) summary,review,updated,i.gaps,i.unknowns,(SELECT state FROM batch_items WHERE track=t.id ORDER BY batch DESC LIMIT 1) fill FROM {relation} ORDER BY {order} LIMIT 40 OFFSET ?",
                (*args, page * 40),
            )
        ]
        for row in rows:
            row["summary"] = json.loads(row["summary"])
            for key in ("gaps", "unknowns"):
                row[key] = json.loads(row[key] or "[]")
        stats = db.execute(
            "SELECT count(distinct tracks.id),count(distinct artist),count(distinct album) FROM tracks LEFT JOIN credits ON track=tracks.id WHERE scope=?",
            (scope,),
        ).fetchone()
        tasks = [
            dict(r)
            for r in db.execute(
                """SELECT * FROM tasks WHERE scope=? AND (id IN (SELECT id FROM tasks WHERE scope=? ORDER BY id DESC LIMIT 10) OR status IN ('中断','已取消','失败') AND EXISTS(SELECT 1 FROM work WHERE task=tasks.id AND state='待处理')) ORDER BY id DESC""",
                (scope, scope),
            )
        ]
        for task in tasks:
            task["options"] = json.loads(task["options"])
            task["progress"] = [
                dict(r)
                for r in db.execute(
                    "SELECT fmt,state,count(*) AS n,sum(audio) AS audio,sum(extra) AS extra FROM work WHERE task=? GROUP BY fmt,state",
                    (task["id"],),
                )
            ]
        return {
            **workspace.overview(db, scope, indexed=True),
            "rows": rows,
            "scope": scope,
            "scopes": scopes,
            "stats": list(stats),
            "total": db.execute(f"SELECT count(*) FROM {relation}", args).fetchone()[0],
            "history": [
                dict(r)
                for r in db.execute(
                    "SELECT id,kind,started,status FROM tasks WHERE scope=? ORDER BY id DESC",
                    (scope,),
                )
            ],
            "tasks": tasks,
            "bytes": self.path.stat().st_size,
            "version": db.execute("PRAGMA user_version").fetchone()[0],
            "backups": sorted(
                [
                    p.name
                    for p in self.path.parent.glob("library-*.bak")
                    if not p.is_symlink()
                ],
                reverse=True,
            ),
        }


def detail(db, scope, tid):
    """仅返回当前资料分区中的曲目及调查证据。"""
    if not db.execute(
        "SELECT 1 FROM tracks WHERE id=? AND scope=?", (tid, scope)
    ).fetchone():
        raise Failure(404, "song_missing")
    rows = db.execute("SELECT * FROM observations WHERE track=?", (tid,)).fetchall()
    values = {r["source"]: json.loads(r["value"]) for r in rows if r["verified"]}
    asset = db.execute("SELECT preview FROM assets WHERE track=?", (tid,)).fetchone()
    return {
        "previous": {
            r["source"]: json.loads(r["value"]) for r in rows if not r["verified"]
        },
        "attempts": [
            dict(r)
            for r in db.execute(
                "SELECT task,state,errors,stamp,audio,extra FROM work JOIN tasks ON tasks.id=task WHERE scope=? AND sid=(SELECT sid FROM tracks WHERE id=?) ORDER BY task DESC LIMIT 5",
                (scope, tid),
            )
        ],
        "values": values,
        "updated": {r["source"]: r["updated"] for r in rows},
        "comparison": compare(values),
        "preview": asset[0] if asset and "原曲" in values else None,
    }


def report(db, scope):
    """按来源汇总已验证的空字段与首次差异。"""
    counts = {}
    for (tid,) in db.execute(
        "SELECT id FROM tracks WHERE scope=? AND review=0", (scope,)
    ):
        values = {
            s: json.loads(v)
            for s, v in db.execute(
                "SELECT source,value FROM observations WHERE track=? AND verified=1",
                (tid,),
            )
        }
        for row in compare(values):
            for s, v in row["cells"].items():
                n = counts.setdefault(s, {}).setdefault(row["field"], [0, 0, 0])
                n[0] += 1
                n[1] += int(not v)
                n[2] += int(s in row["first"])
    return counts
