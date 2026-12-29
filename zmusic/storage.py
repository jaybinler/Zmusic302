"""单事件循环下的 SQLite 状态。连接只在创建线程使用。"""

import hashlib
import json
import logging
import sqlite3
import time
from pathlib import Path


def digest(*values):
    """以不可歧义的 JSON 序列生成缓存键。"""
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


class Store:
    """维护文件定位缓存和脱敏记录，禁止保存授权及签名 URL。"""

    def __init__(self, folder):
        self.path = Path(folder) / "zmusic.db"
        self.db = sqlite3.connect(self.path, timeout=0.05, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        if self.db.execute("PRAGMA user_version").fetchone()[0] > 1:
            raise ValueError("database_too_new")
        self.db.executescript("""
            BEGIN;
            CREATE TABLE IF NOT EXISTS files(
              key TEXT PRIMARY KEY, kind TEXT, path TEXT, size INTEGER,
              fid TEXT, pc TEXT, expires INTEGER);
            CREATE INDEX IF NOT EXISTS expiry ON files(expires);
            CREATE TABLE IF NOT EXISTS events(
              seq INTEGER PRIMARY KEY, ts INTEGER, rid TEXT, route TEXT, media INTEGER,
              song TEXT, title TEXT, status INTEGER, code TEXT, ms INTEGER, hit INTEGER);
            CREATE INDEX IF NOT EXISTS by_time ON events(ts);
            CREATE TABLE IF NOT EXISTS host_sources(host TEXT,source TEXT,PRIMARY KEY(host,source));
            CREATE TABLE IF NOT EXISTS hosts(host TEXT PRIMARY KEY, seen INTEGER);
            CREATE TABLE IF NOT EXISTS admin(id INTEGER PRIMARY KEY CHECK(id=1),
              username TEXT, salt BLOB, verifier BLOB);
            PRAGMA user_version=1;
            COMMIT;
        """)
        # 只新增可空列，旧版本的显式列写入也可继续使用。
        if "trace" not in {
            r["name"] for r in self.db.execute("PRAGMA table_info(events)")
        }:
            self.db.execute("ALTER TABLE events ADD COLUMN trace TEXT")
        self.next_cleanup = 0
        self.revision = 0
        self.checks = {}
        self.playback_alerts = {}
        self.art = {}

    def remember_art(self, key, mime, body):
        """只在内存中保留最近 32 张小封面，供已登录管理员查看。"""
        self.art.pop(key, None)
        if len(self.art) >= 32:
            self.art.pop(next(iter(self.art)))
        self.art[key] = (mime, body)

    def get(self, key):
        """仅返回有效条目。"""
        return self.db.execute(
            "SELECT * FROM files WHERE key=? AND expires>?", (key, time.time())
        ).fetchone()

    def put(self, key, kind, path, size, fid, pc, ttl):
        """覆盖单条定位结果。"""
        if ttl:
            self.db.execute(
                "INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?)",
                (
                    key,
                    kind,
                    "/" + "/".join(path),
                    size,
                    str(fid),
                    pc,
                    int(time.time()) + ttl,
                ),
            )

    def clear(self, key):
        """按键、过期状态或全部清除。"""
        if key == "all":
            self.db.execute("DELETE FROM files")
        elif key == "expired":
            self.db.execute("DELETE FROM files WHERE expires<=?", (time.time(),))
        else:
            self.db.execute("DELETE FROM files WHERE key=?", (key,))

    def files(self, query, offset):
        """只返回管理界面所需的字段，不返回 PickCode。"""
        args = (query, query)
        where = " FROM files WHERE instr(path,?) OR instr(key,?)"
        count = self.db.execute("SELECT count(*)" + where, args).fetchone()[0]
        rows = self.db.execute(
            "SELECT key,kind,path,size,expires"
            + where
            + " ORDER BY expires DESC LIMIT 50 OFFSET ?",
            (*args, offset),
        )
        return dict(total=count, entries=list(map(dict, rows)))

    def discover(self, host, source="未知"):
        """仅登记候选主机名，不自动信任。"""
        self.db.execute(
            "INSERT OR REPLACE INTO hosts VALUES(?,?)", (host, int(time.time()))
        )

        self.db.execute(
            "INSERT OR IGNORE INTO host_sources VALUES(?,?)", (host, source)
        )

    def cleanup(self, days):
        """按配置进行周期性保留清理。"""
        now = int(time.time())
        if now >= self.next_cleanup:
            self.clear("expired")
            for table, column in (("events", "ts"), ("hosts", "seen")):
                self.db.execute(
                    f"DELETE FROM {table} WHERE {column}<?", (now - days * 86400,)
                )
            self.db.execute(
                "DELETE FROM host_sources WHERE host NOT IN (SELECT host FROM hosts)"
            )
            self.next_cleanup = now + 3600

    def record(self, cfg, rid, route, media, details, status, code, ms):
        """审计故障不能改变已生成的播放响应。"""
        try:
            finished = time.time_ns() // 1_000_000
            trace = details.get("trace")
            if trace:
                trace["end"] = finished
                if not cfg.log_titles:
                    trace.pop("track", None)
            self.cleanup(cfg.log_days)
            self.db.execute(
                """INSERT INTO events(ts,rid,route,media,song,title,status,code,ms,hit,trace)
                              VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    finished // 1000,
                    rid,
                    route,
                    media,
                    details.get("song"),
                    details.get("title") if cfg.log_titles else None,
                    status,
                    code,
                    ms,
                    details.get("hit"),
                    json.dumps(trace, separators=(",", ":")) if trace else None,
                ),
            )
            self.revision += 1
        except sqlite3.Error:
            logging.warning("audit_unavailable")

    def logs(self, kind="", query="", status=0, since=0, offset=0, titles=True):
        """参数化筛选脱敏记录。"""
        conditions = {
            "switch": "(media=1 OR route IN ('scrobble','getSong','getPlayQueue','savePlayQueue') OR status>=400)",
            "unknown": "code='unknown_route'",
            "reports": "route='scrobble'",
            "media": "media=1",
            "error": "status>=400",
            "redirect": "status=302",
            "cdn": "code IN ('unapproved_host','non_public_target','invalid_target')",
            "auth": "code IN ('session_expired','authorization_unavailable','song_denied','token_rejected','invalid_token_file','token_unavailable')",
            "cache": "code='cache_error' OR hit=0",
        }
        clause = conditions.get(kind, "1")
        rows = self.db.execute(
            f"""SELECT * FROM events WHERE {clause} AND ts>=?
            AND (?=0 OR status=?) AND (instr(rid,?) OR instr(code,?) OR instr(route,?) OR instr(song,?) OR (? AND instr(title,?))
            OR instr(CASE WHEN json_valid(trace) THEN json_extract(trace,'$.artKey') END,?))
            ORDER BY seq DESC LIMIT 50 OFFSET ?""",
            (since, status, status, *([query] * 4), titles, query, query, offset),
        )
        result = list(map(dict, rows))
        for item in result:
            if not titles:
                item["title"] = None
            if item["trace"]:
                try:
                    item["trace"] = json.loads(item["trace"])
                    if not titles and isinstance(item["trace"], dict):
                        item["trace"].pop("track", None)
                except (TypeError, ValueError):
                    item["trace"] = None
        return result

    def stats(self, hours=24):
        """按同一滚动时间窗统计请求和逐级目录查询。"""
        now = int(time.time())
        hourly = self.db.execute(
            """SELECT ts/3600 AS hour, count(*) AS total, sum(status=302) AS ok,
            sum(ms) AS duration, sum(hit) AS hits, count(hit) AS attempts,
            sum(code='busy') AS busy,
            coalesce(sum(CASE WHEN json_valid(trace) THEN json_extract(trace,'$.duplicateRange') END),0) AS duplicates,
            coalesce(sum(CASE WHEN json_valid(trace) THEN json_extract(trace,'$.joined') END),0) AS joined,
            coalesce(max(CASE WHEN json_valid(trace) THEN json_extract(trace,'$.active') END),0) AS peak,
            coalesce(max(CASE WHEN json_valid(trace) THEN json_extract(trace,'$.queued') END),0) AS queuePeak,
            coalesce(sum(CASE WHEN json_valid(trace) THEN json_extract(trace,'$.dirHits') END),0) AS dirHits,
            coalesce(sum(CASE WHEN json_valid(trace) THEN json_extract(trace,'$.dirQueries') END),0) AS dirQueries FROM events
            WHERE ts>=? AND media=1 GROUP BY hour ORDER BY hour""",
            (now - hours * 3600,),
        )
        return dict(
            hourly=list(map(dict, hourly)),
            comparison=list(
                map(
                    dict,
                    self.db.execute(
                        """
                SELECT hit,count(*) AS samples,round(avg(ms)) AS average
                FROM events WHERE ts>=? AND media=1 AND status=302 AND hit IS NOT NULL
                GROUP BY hit""",
                        (now - hours * 3600,),
                    ),
                )
            ),
            unknown=list(
                map(
                    dict,
                    self.db.execute(
                        """
                SELECT route,count(*) AS requests,max(ts) AS last
                FROM events WHERE ts>=? AND code='unknown_route'
                GROUP BY route ORDER BY requests DESC,last DESC LIMIT 10""",
                        (now - hours * 3600,),
                    ),
                )
            ),
            hours=hours,
            now=now,
            checks=self.checks,
            playbackAlerts=self.playback_alerts,
            count=self.db.execute("SELECT count(*) FROM files").fetchone()[0],
            bytes=sum(
                p.stat().st_size
                for p in self.path.parent.glob("zmusic.db*")
                if p.is_file()
            ),
            hosts=list(
                map(
                    dict,
                    self.db.execute(
                        "SELECT hosts.*,(SELECT group_concat(source) FROM host_sources WHERE host=hosts.host) sources FROM hosts ORDER BY seen DESC"
                    ),
                )
            ),
        )
