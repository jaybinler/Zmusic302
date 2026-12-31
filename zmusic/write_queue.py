"""单实例持久队列。预览只记录扫描命中，确认后每首复用单曲预检和补偿。"""

import asyncio
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import replace
from typing import Literal

import httpx
from pydantic import Field

from . import (
    cloud,
    drive_batch,
    drive_check,
    drive_sync,
    original_store,
    originals,
    source_match,
    write_guard,
    write_history,
    writeback,
)
from .drive_check import require
from .settings import Failure, Model, sync_enabled
from .storage import digest


class Request(Model):
    """管理端只传分区、已扫描曲目和短时确认票据。"""

    action: Literal[
        "preview", "start", "status", "detail", "pause", "resume", "cancel", "retry"
    ]
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    session: str = Field(default="", max_length=48)
    kind: Literal["write", "sync", "restore", "clean"] = "write"
    target: Literal["nas", "cloud", "both"] = "nas"
    tracks: list[int] = Field(default_factory=list, max_length=30000)
    whole: bool = False
    ticket: str = Field(default="", max_length=48)
    job: int = Field(default=0, ge=0, le=2**63 - 1)
    page: int = Field(default=0, ge=0, le=1000000)
    result: Literal[
        "", "pending", "working", "done", "failed", "cancelled", "skipped"
    ] = ""
    confirm: str = Field(default="", max_length=24)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY,scope TEXT,kind TEXT,target TEXT,state TEXT,settings TEXT,account TEXT,scan TEXT,skipped INTEGER);
CREATE TABLE IF NOT EXISTS entries(job INTEGER,track INTEGER,title TEXT,sid TEXT,token TEXT,proof TEXT,state TEXT,detail TEXT,PRIMARY KEY(job,track));
CREATE INDEX IF NOT EXISTS progression ON entries(job,state,track);
"""


async def _account(cfg):
    async with httpx.AsyncClient(timeout=12, trust_env=False) as auth:
        _, uid = await cloud._authorize(auth, cfg.tgtodrive)
        return digest(uid)


class Queue:
    """独立数据库保存任务，文件切换与手动单曲操作共享互斥锁。"""

    def __init__(self, service):
        self.service = service
        self.rt = service.library.rt
        self.path = service.library.catalog.path.resolve().with_name("write-queue.db")
        self.lock = threading.Lock()
        self.delay = 3
        self.directories = {}
        self.pending = None
        self.worker = None
        self.job = None
        self.stopping = False
        self.error = ""

    def _db(self):
        require(not self.path.is_symlink(), "队列路径异常")
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        db.executescript(_SCHEMA + write_history.SCHEMA)
        return db

    def _settings(self):
        cfg = self.rt.cfg
        return digest(
            sync_enabled(cfg),
            [m.model_dump() for m in cfg.mappings],
            getattr(cfg.tgtodrive, "base_url", ""),
            str(writeback._root("ZMUSIC_SOURCE_ROOT")),
            str(writeback._root("ZMUSIC_WRITE_ROOT")),
            str(
                writeback._root("ZMUSIC_BACKUP_ROOT")
                or writeback._root("ZMUSIC_COPY_ROOT")
            ),
        )

    def _preview(self, c, admin):
        svc = self.service
        require(svc.guard.acquire(False), "正在处理单曲")
        try:
            svc._validate(c)
            require(not c.whole or svc.scan_done, "请先完成分区扫描")
            originals._roots(svc)
            enabled = sync_enabled(self.rt.cfg)
            require(c.kind != "sync" or enabled, "请先开启 115 正式同步")
            target = (
                ("both" if enabled else "nas")
                if c.kind == "write"
                else ("cloud" if c.kind == "sync" else c.target)
            )
            require(target == "nas" or enabled, "请先开启 115 正式同步")
            ids = list(svc.selection) if c.whole else list(dict.fromkeys(c.tracks))
            require(
                ids and all(t in svc.selection for t in ids), "请选择本次扫描内的曲目"
            )
            records = original_store.registry(originals._journal(svc))
            rows = []
            skipped_rows = []
            for track in ids:
                sid, rel, token, title, _ = svc.selection[track]
                record = records.get(digest(c.scope, sid))
                if (
                    not rel
                    or (c.kind == "write" and not token)
                    or (record and record.get("switching"))
                ):
                    skipped_rows.append(
                        (track, title, "未匹配、无可写变更或切换未完成")
                    )
                    continue
                if c.kind != "write":
                    if not record or record["relative"].casefold() != rel.casefold():
                        skipped_rows.append((track, title, "没有匹配的整理登记"))
                        continue
                    if c.kind in ("clean", "restore") and (
                        (target != "cloud" and record.get("nasCleared"))
                        or (target != "nas" and not record.get("backups"))
                    ):
                        skipped_rows.append((track, title, "所选端缺少备份登记"))
                        continue
                rows.append((track, title, sid, token or "", digest(record)))
            require(rows, "没有符合条件的曲目，请检查变更、备份和复核状态")
            groups = (
                drive_batch.partition(rows, svc.selection)
                if target != "nas" and c.kind in ("write", "sync")
                else {}
            )
            settings = self._settings()
            account = asyncio.run(_account(self.rt.cfg))
            code = secrets.token_hex(24)
            skipped = len(ids) - len(rows)
            self.pending = (
                digest(admin, c.scope, code),
                time.monotonic() + 300,
                (
                    c.scope,
                    c.kind,
                    target,
                    "running",
                    settings,
                    account,
                    c.session,
                    skipped,
                ),
                rows,
                skipped_rows,
                groups,
            )
            return {
                "ticket": code,
                "count": len(rows),
                "parts": len(set(groups.values())),
                "skipped": skipped,
                "kind": c.kind,
                "target": target,
                "sample": [r[1] for r in rows[:5]],
                "tracks": [r[0] for r in rows],
            }
        finally:
            svc.guard.release()

    def _status(self, db, scope, cmd=None):
        job = write_history.job_row(db, scope, cmd.job if cmd else 0)
        if not job:
            return {"error": self.error}
        counts = dict(
            db.execute(
                "SELECT state,count(*) FROM entries WHERE job=? GROUP BY state",
                (job["id"],),
            )
        )
        counts.pop("skipped", None)
        reviews = 0
        if job["state"] == "paused":
            reviews = db.execute(
                "SELECT count(*) FROM entries WHERE job=? AND state='pending' AND detail!=''",
                (job["id"],),
            ).fetchone()[0]
        info = (
            write_history.details(db, job, cmd)
            if cmd
            else {
                "rows": [
                    dict(r)
                    for r in db.execute(
                        "SELECT track,title,state,detail FROM entries WHERE job=? AND state IN ('failed','working') ORDER BY state DESC,track LIMIT 50",
                        (job["id"],),
                    )
                ]
            }
        )
        return {
            **{
                k: job[k]
                for k in (
                    "id",
                    "kind",
                    "target",
                    "state",
                    "skipped",
                    "created",
                    "started",
                    "ended",
                    "parent",
                )
            },
            "counts": counts,
            "reviewCount": reviews,
            "review": bool(reviews),
            **write_history.wait_info(db, job["id"]),
            **write_history.progress(db, job["id"]),
            **info,
            "error": "设置或挂载已变化，请恢复原设置后继续，或取消并重新预览"
            if job["state"] == "paused" and job["settings"] != self._settings()
            else self.error,
        }

    def request(self, c, admin):
        """校验管理员绑定和任务状态；清理另需输入确认词。"""
        try:
            if c.action == "status" and not self.path.exists():
                return {}
            with self.lock:
                if c.action == "preview":
                    return self._preview(c, admin)
                with closing(self._db()) as db, db:
                    if c.action == "start":
                        pending, self.pending = self.pending, None
                        require(
                            pending
                            and pending[0] == digest(admin, c.scope, c.ticket)
                            and pending[1] > time.monotonic(),
                            "请重新预览批次",
                        )
                        _, _, plan, rows, skipped_rows, groups = pending
                        require(
                            plan[1] != "clean" or c.confirm == "清理备份",
                            "请输入清理备份",
                        )
                        require(
                            plan[4] == self._settings()
                            and plan[6] == self.service.session,
                            "配置或扫描变化，请重新预览",
                        )
                        require(
                            not db.execute(
                                "SELECT 1 FROM jobs WHERE state IN ('running','paused')"
                            ).fetchone(),
                            "已有未结束的批次",
                        )
                        job = db.execute(
                            "INSERT INTO jobs(scope,kind,target,state,settings,account,scan,skipped) VALUES(?,?,?,?,?,?,?,?)",
                            plan,
                        ).lastrowid
                        write_history.record(db, job)
                        db.executemany(
                            "INSERT INTO directory_parts VALUES(?,?,?)",
                            ((job, track, part) for track, part in groups.items()),
                        )
                        db.executemany(
                            "INSERT INTO entries VALUES(?,?,?,NULL,NULL,NULL,'skipped',?)",
                            ((job, *r) for r in skipped_rows),
                        )
                        db.executemany(
                            "INSERT INTO entries VALUES(?,?,?,?,?,?,'pending','')",
                            ((job, *row) for row in rows),
                        )
                    elif c.action == "detail":
                        require(c.job, "请选择任务")
                        return self._status(db, c.scope, c)
                    elif c.action != "status":
                        require(c.job, "请选择任务")
                        current = write_history.job_row(db, c.scope, c.job)
                        if c.action == "retry":
                            write_history.retry(db, current, self._settings())
                            return self._status(db, c.scope)
                        else:
                            require(
                                current["state"] in ("running", "paused"), "任务已结束"
                            )
                            state = {
                                "pause": "paused",
                                "resume": "running",
                                "cancel": "cancelled",
                            }[c.action]
                            wait = write_history.wait_info(db, c.job)
                            if wait and state == "running":
                                db.execute(
                                    "UPDATE write_wait SET automatic=1 WHERE job=?",
                                    (c.job,),
                                )
                                return self._status(db, c.scope)
                            if state == "paused":
                                db.execute(
                                    "UPDATE write_wait SET automatic=0 WHERE job=?",
                                    (c.job,),
                                )
                            if state == "cancelled":
                                db.execute(
                                    "DELETE FROM write_wait WHERE job=?", (c.job,)
                                )
                                db.execute(
                                    "UPDATE entries SET state='cancelled' WHERE job=? AND state='pending'",
                                    (c.job,),
                                )
                        if (
                            state == "cancelled"
                            and not db.execute(
                                "SELECT 1 FROM entries WHERE job=? AND state='working'",
                                (c.job,),
                            ).fetchone()
                        ):
                            db.execute(
                                "UPDATE job_clock SET ended=? WHERE job=?",
                                (time.time(), c.job),
                            )
                        db.execute("UPDATE jobs SET state=? WHERE id=?", (state, c.job))
                    return self._status(db, c.scope)
        except Failure:
            raise
        except (
            sqlite3.Error,
            OSError,
            httpx.HTTPError,
            ValueError,
            KeyError,
            AttributeError,
        ) as exc:
            raise Failure(
                409, "批量预检失败，请核对授权、挂载和队列 · " + type(exc).__name__
            ) from None

    def _legacy_groups(self, db):
        """旧版历史任务仅在用户新建重试后按当前本地身份分组，原任务保持原样。"""
        job = db.execute("""SELECT j.* FROM jobs j JOIN job_clock c ON c.job=j.id
            WHERE j.state='running' AND c.parent IS NOT NULL AND j.kind IN ('write','sync')
            AND j.target!='nas' AND c.started IS NULL
            AND NOT EXISTS(SELECT 1 FROM directory_parts WHERE job=j.id) LIMIT 1""").fetchone()
        if not job or job["settings"] != self._settings():
            return
        rows = db.execute(
            "SELECT track,sid FROM entries WHERE job=? AND state='pending' ORDER BY track",
            (job["id"],),
        ).fetchall()
        if len(rows) < 2:
            return
        with self.service.guard:
            svc = writeback.Service(self.service.library)
            try:
                svc.execute(writeback.Request(action="scan", scope=job["scope"]))
                selection = {}
                with closing(
                    sqlite3.connect(
                        svc.library.catalog.path.resolve().as_uri() + "?mode=ro",
                        uri=True,
                        timeout=2,
                    )
                ) as catalog:
                    for track, sid in rows:
                        found = catalog.execute(
                            "SELECT identity FROM tracks WHERE scope=? AND id=? AND sid=?",
                            (job["scope"], track, sid),
                        ).fetchone()
                        files = svc.index.matches.get(found[0], ()) if found else ()
                        if len(files) == 1:
                            selection[track] = (
                                sid,
                                files[0].path.relative_to(svc.index.root).as_posix(),
                            )
                parts = drive_batch.partition(
                    [(track,) for track in selection], selection
                )
            except (Failure, OSError, ValueError, sqlite3.Error):
                return
        with self.lock, db:
            if (
                parts
                and db.execute(
                    "SELECT 1 FROM jobs WHERE id=? AND state='running'", (job["id"],)
                ).fetchone()
            ):
                db.executemany(
                    "INSERT OR IGNORE INTO directory_parts VALUES(?,?,?)",
                    ((job["id"], track, part) for track, part in parts.items()),
                )
                self.worker, self.job = svc, job["id"]
                self.directories.clear()

    def _run(self, job, row, deferred=None):
        require(job["settings"] == self._settings(), "设置或挂载已变化，请重新创建批次")
        svc = self.worker
        if not svc or job["id"] != self.job:
            svc = writeback.Service(self.service.library)
            svc.execute(writeback.Request(action="scan", scope=job["scope"]))
            self.directories.clear()
            self.worker, self.job = svc, job["id"]
        svc.session = job["scan"]
        key = digest(job["scope"], row["sid"])
        record = original_store.registry(originals._journal(svc)).get(key)
        task = f"{job['original'] or job['id']}/{row['track']}/{job['scan']}"
        committed = record and record.get("lastTask") == task
        kind, target = job["kind"], job["target"]
        actions = [kind]
        if kind == "restore":
            actions = (["restore"] if target != "cloud" else []) + (
                ["restore115"] if target != "nas" else []
            )
        if committed:
            if kind == "write":
                actions = ["sync"] if target == "both" else []
            elif kind == "restore":
                actions = [a for a in actions if a != "restore"]
        expected = row["proof"]
        if committed or (record and record.get("activeTask") == task):
            expected = digest(record)
        messages = []
        for action in actions:
            svc.session = job["scan"]
            cmd = originals.Command(
                scope=job["scope"],
                action=action,
                session=svc.session,
                track=row["track"],
                token=row["token"],
            )
            items, _ = writeback._snapshot(
                svc.library.catalog.path, cmd.scope, 0, cmd.track, svc.index
            )
            require(items and items[0]["sid"] == row["sid"], "曲目身份已变化")
            kwargs = {
                "task": task,
                "account": job["account"],
                "target": target,
                "expected": expected,
            }
            guard = write_guard.current()
            if record and record.get("switching") and action == "sync":
                require(
                    record.get("activeTask") == task, "中断任务身份变化，请人工复核"
                )
                guard.phase = "中断复核"
                result = originals.resume_sync(svc, cmd, task, job["account"], deferred)
                if deferred is not None:
                    return "中断待核实"
                require(result.startswith("双端已同步"), result)
                return "中断复核 · " + result
            guard.preview = action in ("write", "sync")
            try:
                check = originals.execute(svc, cmd, task, **kwargs)
            finally:
                guard.preview = False
            guard.phase = "提交前复核"
            require(job["settings"] == self._settings(), "设置已变化")
            if action == "write":
                require(check["sync"] == (target == "both"), "同步设置已变化")
            result = originals.execute(
                svc,
                cmd.model_copy(update={"ticket": check["ticket"]}),
                task,
                deferred=deferred,
                **kwargs,
            )
            messages.append(result["message"])
            require(result.get("synced", True), " · ".join(messages))
            if action == "restore" and target == "both":
                updated = original_store.registry(originals._journal(svc))[key]
                expected = digest(updated)
                self._refresh(svc, updated["relative"])
        return " · ".join(messages) or "已核验上次提交"

    def _refresh(self, svc, relative):
        # 双端恢复只刷新刚替换的 NAS 文件，避免每首都遍历整个目录树。
        index = svc.index
        old = index.files[relative]
        new = replace(old, stamp=source_match.stamp(old.path, index.root))
        index.files[relative] = new
        for key in old.origins:
            index.matches[key] = [new if f is old else f for f in index.matches[key]]

    async def _probe(self, job):
        cfg = self.rt.cfg
        async with httpx.AsyncClient(timeout=12, trust_env=False) as auth:
            cookie, uid = await cloud._authorize(auth, cfg.tgtodrive)
        require(digest(uid) == job["account"], "115 账号已变化")
        async with httpx.AsyncClient(
            timeout=12,
            trust_env=False,
            headers={"Cookie": cookie, "User-Agent": drive_sync.UA},
        ) as client:
            await drive_check.listing(client, 0)

    def _wake(self, db):
        job = db.execute(
            """SELECT j.* FROM jobs j JOIN write_wait w ON w.job=j.id
            WHERE j.state='paused' AND w.automatic=1 AND w.until<=? LIMIT 1""",
            (time.time(),),
        ).fetchone()
        if not job:
            return
        with self.service.guard, write_guard.batch(phase="恢复探测") as guard:
            try:
                require(job["settings"] == self._settings(), "设置或挂载已变化")
                asyncio.run(self._probe(job))
            except (
                Failure,
                httpx.HTTPError,
                ValueError,
                KeyError,
                TypeError,
                OSError,
            ) as exc:
                if not guard.reason:
                    guard.reason = "恢复探测 · " + (
                        exc.code if isinstance(exc, Failure) else type(exc).__name__
                    )
                    guard.delay = 600
                    manual = True
                else:
                    manual = False
            else:
                manual = False
        with self.lock, db:
            wait = write_history.wait_info(db, job["id"])
            if not wait.get("automatic"):
                return
            if guard.reason:
                write_guard.postpone(db, job["id"], guard, automatic=not manual)
                return
            db.execute("DELETE FROM write_wait WHERE job=?", (job["id"],))
            db.execute(
                "UPDATE jobs SET state='running' WHERE id=? AND state='paused'",
                (job["id"],),
            )
            self.worker = None

    def _group(self, db, job, rows):
        results = {}
        deferred = {}

        def running():
            return job["settings"] == self._settings() and (
                db.execute(
                    "SELECT state FROM jobs WHERE id=?", (job["id"],)
                ).fetchone()[0]
                == "running"
            )

        with (
            self.service.guard,
            write_guard.batch(album={}, directories=self.directories) as guard,
        ):
            try:
                for row in rows:
                    if not running():
                        break
                    guard.phase = "双端预检"
                    track = row["track"]
                    try:
                        msg = self._run(job, row, deferred)
                        if track not in deferred:
                            results[track] = ("done", msg)
                    except Exception as exc:  # noqa: BLE001 - 单曲失败隔离并保存其余曲目
                        if not guard.reason:
                            results[track] = ("failed", drive_batch.reason(exc))
                        if guard.reason or not deferred:
                            break
                        continue
                if deferred and not guard.reason and running():
                    drive_batch.run(
                        self.rt,
                        originals._journal(self.worker),
                        deferred,
                        results,
                        running,
                    )
            except Exception as exc:  # noqa: BLE001 - 目录异常必须释放工作中的队列条目
                if not guard.reason:
                    for track in deferred:
                        results.setdefault(track, ("failed", drive_batch.reason(exc)))
            finally:
                self.service.session = ""
                self.worker = None
        with self.lock, db:
            current = db.execute(
                "SELECT state FROM jobs WHERE id=?", (job["id"],)
            ).fetchone()[0]
            drive_batch.count(db, job["id"], guard.requests)
            if guard.reason and current != "cancelled":
                write_guard.postpone(
                    db, job["id"], guard, automatic=current == "running"
                )
            for row in rows:
                track = row["track"]
                state, msg = results.get(
                    track, ("pending", guard.reason if track in deferred else "")
                )
                if state == "pending" and current == "cancelled":
                    state = "failed" if track in deferred else "cancelled"
                    if track in deferred:
                        msg = "NAS 已处理，115 状态待复核"
                db.execute(
                    "UPDATE entries SET state=?,detail=? WHERE job=? AND track=?",
                    (state, msg, job["id"], track),
                )
            if current == "cancelled":
                db.execute(
                    "UPDATE job_clock SET ended=? WHERE job=?", (time.time(), job["id"])
                )
        return True

    def step(self):
        """优先逐曲复核中断项，再领取同一目录的子批次。"""
        if not self.path.exists():
            return False
        with closing(self._db()) as db:
            self._wake(db)
            self._legacy_groups(db)
            with self.lock, db:
                job = db.execute(
                    "SELECT j.*,c.original FROM jobs j LEFT JOIN job_clock c ON j.id=c.job WHERE j.state='running' ORDER BY j.id LIMIT 1"
                ).fetchone()
                if not job:
                    return False
                if job["settings"] != self._settings():
                    db.execute(
                        "UPDATE jobs SET state='paused' WHERE id=?", (job["id"],)
                    )
                    return False
                row = db.execute(
                    """SELECT e.*,p.part FROM entries e LEFT JOIN directory_parts p
                    ON p.job=e.job AND p.track=e.track WHERE e.job=? AND e.state IN ('pending','working')
                    ORDER BY e.state DESC,p.part,e.track LIMIT 1""",
                    (job["id"],),
                ).fetchone()
                if not row:
                    db.execute("UPDATE jobs SET state='done' WHERE id=?", (job["id"],))
                    db.execute(
                        "UPDATE job_clock SET ended=? WHERE job=?",
                        (time.time(), job["id"]),
                    )
                    self.worker = None
                    return False
                db.execute(
                    "UPDATE job_clock SET started=? WHERE job=? AND started IS NULL",
                    (time.time(), job["id"]),
                )
                group = []
                if row["part"] and row["state"] == "pending":
                    group = db.execute(
                        """SELECT e.* FROM entries e JOIN directory_parts p
                        ON p.job=e.job AND p.track=e.track WHERE e.job=? AND p.part=? AND e.state='pending'
                        ORDER BY e.track LIMIT 20""",
                        (job["id"], row["part"]),
                    ).fetchall()
                self.delay = 5 if row["part"] else 3
                args = (job["id"], row["track"])
                db.execute(
                    "UPDATE entries SET state='working',detail='' WHERE job=? AND track=?",
                    args,
                )
                if len(group) > 1:
                    db.executemany(
                        "UPDATE entries SET state='working',detail='' WHERE job=? AND track=?",
                        ((job["id"], r["track"]) for r in group),
                    )
            if len(group) > 1:
                return self._group(db, job, group)
            with (
                self.service.guard,
                write_guard.batch(directories=self.directories) as guard,
            ):
                try:
                    msg = self._run(job, row)
                    state = "done"
                except Exception as exc:  # noqa: BLE001 - 逐曲隔离，失败后必须复查证据
                    state = "failed"
                    msg = exc.code if isinstance(exc, Failure) else type(exc).__name__
                self.service.session = ""
            with self.lock, db:
                drive_batch.count(db, job["id"], guard.requests)
                if guard.reason:
                    current = db.execute(
                        "SELECT state FROM jobs WHERE id=?", (job["id"],)
                    ).fetchone()[0]
                    if current != "cancelled":
                        if state == "failed" and job["kind"] in ("write", "sync"):
                            state = "pending"
                            if guard.reason not in msg:
                                msg += " · " + guard.reason
                        write_guard.postpone(
                            db, job["id"], guard, automatic=current == "running"
                        )
                    self.worker = None
                db.execute(
                    "UPDATE entries SET state=?,detail=? WHERE job=? AND track=?",
                    (state, msg, *args),
                )
                db.execute(
                    "UPDATE job_clock SET ended=? WHERE job=? AND EXISTS(SELECT 1 FROM jobs WHERE id=? AND state='cancelled')",
                    (time.time(), job["id"], job["id"]),
                )
            return True

    async def dispatch(self):
        """由管理服务生命周期启动，停止时不再领取下一首。"""
        while not self.stopping:
            try:
                busy = await asyncio.to_thread(self.step)
                self.error = ""
            except (sqlite3.Error, Failure, OSError, RuntimeError, ValueError) as exc:
                self.error = "队列暂不可用 · " + type(exc).__name__
                busy = False
            await asyncio.sleep(self.delay if busy else 2)
