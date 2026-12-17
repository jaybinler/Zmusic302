"""管理员扫描、被动采集与单曲调查。任务凭据仅在运行期间保留。"""

import asyncio
import json
import sqlite3
import time
from typing import Literal
from xml.etree import ElementTree

import httpx
from pydantic import Field

from . import cloud, tags
from .catalog import FIELDS, Catalog, _put, clean, detail, report
from .diagnostics import _params
from .gateway import create_app
from .settings import Failure, Model
from .storage import digest

READ_ERRORS = (
    Failure,
    httpx.HTTPError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    StopIteration,
    TimeoutError,
)


class Command(Model):
    """管理端命令仅接受曲目 ID 和白名单动作。"""

    action: Literal[
        "list",
        "detail",
        "report",
        "full",
        "incremental",
        "tags",
        "probe",
        "retry",
        "pause",
        "resume",
        "cancel",
        "check",
        "backup",
        "restore",
        "observe",
    ]
    user: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=256)
    scope: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")
    ids: list[str] = Field(default_factory=list, max_length=100)
    tid: int = Field(default=0, ge=0, le=2**63 - 1)
    q: str = Field(default="", max_length=128)
    missing: str = ""
    review: bool = False
    page: int = Field(default=0, ge=0, le=1000000)
    name: str = Field(default="", max_length=128)
    values: dict[str, str] = Field(default_factory=dict, max_length=12)


def _scope(cfg, user):
    return digest(cfg.server.upstream, user)


def _identity(song):
    if song.get("path") and song.get("size"):
        return digest(song["path"], str(song["size"]))


def _sid(song):
    sid = str(song.get("id") or "")
    if (
        not sid
        or len(sid) > 256
        or "://" in sid
        or song.get("isDir") in (True, "true")
        or song.get("isVideo") in (True, "true")
    ):
        raise Failure(409, "song_mismatch")
    return sid


def _capture(db, scope, route, body):
    if isinstance(body, dict):
        songs = [body]
    elif body.lstrip().startswith(b"<"):
        root = ElementTree.fromstring(body)
        if root.get("status") != "ok":
            return
        songs = [r.attrib for r in root.iter() if r.tag.split("}")[-1] == "song"]
    else:
        result = json.loads(body)["subsonic-response"]
        if result.get("status") != "ok":
            return
        songs = result.get("searchResult3", result.get("album", result)).get("song", [])
        if isinstance(songs, dict):
            songs = [songs]
    for song in songs[:200]:
        _put(
            db,
            scope,
            _sid(song),
            {"search3": "网关搜索", "getSong": "网关详情"}.get(route, "浏览"),
            song,
            _identity(song),
        )
        if route in ("search3", "getSong"):
            _put(db, scope, _sid(song), "浏览", song, _identity(song))


def _write(db, sql, args):
    return db.execute(sql, args).lastrowid


def _observe(db, cmd):
    row = db.execute(
        "SELECT sid FROM tracks WHERE scope=? AND id=?", (cmd.scope, cmd.tid)
    ).fetchone()
    if (
        not row
        or cmd.name not in ("极音乐界面", "音流")
        or not set(cmd.values) <= set(FIELDS)
    ):
        raise Failure(400, "invalid_input")
    _put(db, cmd.scope, row[0], cmd.name, cmd.values)
    return detail(db, cmd.scope, cmd.tid)


def _error(exc):
    if isinstance(exc, Failure):
        return exc.code
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    return "read_failed"


async def _request(client, auth, route, **args):
    async with client.stream(
        "GET",
        "/rest/" + route + ".view",
        params={**auth, **args},
        headers={"Accept-Encoding": "identity"},
    ) as r:
        if r.status_code in (404, 405, 501):
            raise Failure(422, "unsupported")
        if r.status_code != 200:
            raise Failure(502, "read_failed")
        data = bytearray()
        async for chunk in r.aiter_bytes():
            data.extend(chunk)
            if len(data) > 8388608:
                raise Failure(422, "metadata_limit")
        if route == "getCoverArt" and tags._image_type(bytes(data)) != "unknown":
            return True
        result = json.loads(data)["subsonic-response"]
        if result.get("status") != "ok":
            code = str(result.get("error", {}).get("code"))
            raise Failure(
                422,
                {
                    "70": "song_missing",
                    "40": "song_denied",
                    "20": "unsupported",
                    "30": "unsupported",
                }.get(code, "upstream_error"),
            )
        return result


async def _resources(client, auth, song):
    out = {}
    for route, args in (
        ("getCoverArt", {"id": song.get("coverArt")}),
        ("getLyrics", {"artist": song.get("artist"), "title": song.get("title")}),
        ("getLyricsBySongId", {"id": song["id"]}),
    ):
        if not all(args.values()):
            out[route] = "缺少引用"
            continue
        try:
            value = await _request(client, auth, route, **args)
            if route == "getCoverArt":
                ok = value is True
            elif route == "getLyrics":
                ok = value.get("lyrics", {}).get("value")
            else:
                ok = value.get("lyricsList", {}).get("structuredLyrics")
            out[route] = "可用" if ok else "无资源"
        except READ_ERRORS as exc:
            out[route] = {"unsupported": "不支持", "song_missing": "无资源"}.get(
                _error(exc), "读取失败"
            )
    return out


class Library:
    """按配置快照隔离后台任务，不在播放请求中等待资料库。"""

    def __init__(self, runtime):
        self.rt = runtime
        self.catalog = Catalog(runtime.store.path.parent)
        self.queue = asyncio.Queue(32)
        self.job = None
        self.gate = asyncio.Event()
        self.control = asyncio.Lock()
        self.restoring = False
        self.dropped = 0

    async def db(self, fn, *args):
        """将同步 SQLite 操作移出事件循环。"""
        return await asyncio.to_thread(self.catalog.run, fn, *args)

    async def sql(self, sql, *args):
        """执行固定参数化写操作。"""
        return await self.db(_write, sql, args)

    def offer(self, cfg, user, route, body):
        """仅接收启用歌名展示后成功授权的有限元数据。"""
        if not cfg.log_titles or not user or self.restoring or cfg is not self.rt.cfg:
            return
        if self.queue.full() or len(body) > 524288:
            self.dropped += 1
            return
        self.queue.put_nowait((cfg, user, route, body))

    async def consume(self):
        """被动写入失败时丢弃本次采集。"""
        while True:
            cfg, user, route, body = await self.queue.get()
            try:
                if cfg is self.rt.cfg and not self.restoring:
                    await self.db(_capture, _scope(cfg, user), route, body)
            except Exception:  # noqa: BLE001 - 被动队列隔离所有坏样本和存储错误。
                self.dropped += 1
            finally:
                self.queue.task_done()

    async def execute(self, cmd):
        """管理端唯一命令入口，互斥保护启动与恢复。"""
        a = cmd.action
        if a == "list":
            if cmd.missing and cmd.missing not in FIELDS:
                raise Failure(400, "invalid_input")
            data = await self.db(
                self.catalog.overview,
                cmd.scope,
                cmd.q,
                cmd.missing,
                cmd.review,
                cmd.page,
            )
            return dict(
                **data,
                dropped=self.dropped,
                active=self.job is not None and not self.job.done(),
            )
        if a == "detail":
            return await self.db(detail, cmd.scope, cmd.tid)
        if a == "report":
            return await self.db(report, cmd.scope)
        if a == "observe":
            return await self.db(_observe, cmd)
        async with self.control:
            busy = self.job and not self.job.done()
            if a in ("cancel", "pause", "resume"):
                if not busy:
                    raise Failure(409, "no_task")
                if a == "cancel":
                    self.cancelled = True
                if a == "pause" and not self.cancelled:
                    self.gate.clear()
                else:
                    self.gate.set()
                await self.sql(
                    "UPDATE tasks SET status=? WHERE id=? AND status IN ('运行中','暂停')",
                    "暂停" if a == "pause" else "运行中",
                    self.task,
                )
                return {"ok": True}
            if busy:
                raise Failure(409, "busy")
            if a in ("backup", "restore", "check"):
                self.restoring = a == "restore"
                try:
                    if self.restoring:
                        await self.queue.join()
                    return await self.db(self.catalog.maintain, a, cmd.name)
                finally:
                    self.restoring = False
            if not cmd.user.strip() or not cmd.password:
                raise Failure(400, "missing_auth")
            cfg = self.rt.cfg
            scope = _scope(cfg, cmd.user)
            if a in ("full", "incremental") and cmd.ids:
                raise Failure(400, "invalid_input")
            if any(not sid or len(sid) > 256 or "://" in sid for sid in cmd.ids):
                raise Failure(400, "invalid_input")
            if a == "retry":

                def retry(db):
                    row = db.execute(
                        "SELECT kind FROM tasks WHERE scope=? AND id=?",
                        (scope, cmd.tid),
                    ).fetchone()
                    if not row:
                        raise Failure(404, "no_task")
                    return row[0], [
                        r[0]
                        for r in db.execute(
                            "SELECT DISTINCT sid FROM failures WHERE task=? AND sid!='' LIMIT 100",
                            (cmd.tid,),
                        )
                    ]

                a, cmd.ids = await self.db(retry)
                if not cmd.ids:
                    raise Failure(400, "no_task")
                if a not in ("tags", "probe"):
                    a = "full"
            if a in ("tags", "probe") and (
                not cmd.ids or (cmd.scope and cmd.scope != scope)
            ):
                raise Failure(400, "scope_mismatch")
            self.task = await self.sql(
                "INSERT INTO tasks(scope,kind,status,started) VALUES(?,?,'运行中',?)",
                scope,
                a,
                int(time.time()),
            )
            self.cancelled = False
            self.gate.set()
            self.job = asyncio.create_task(
                self._run(
                    cfg,
                    scope,
                    a,
                    _params(cmd.user, cmd.password),
                    list(dict.fromkeys(cmd.ids)),
                )
            )
            return {"scope": scope, "id": self.task}

    async def _checkpoint(self, cfg):
        await self.gate.wait()
        if self.cancelled:
            raise Failure(409, "cancelled")
        if self.rt.cfg is not cfg:
            raise Failure(409, "config_changed")

    async def _scan(self, cfg, scope, kind, client, auth):
        offset = 0
        seen = set()
        while True:
            await self._checkpoint(cfg)
            result = await _request(
                client,
                auth,
                "search3",
                query="",
                songOffset=offset,
                songCount=100,
                artistCount=0,
                albumCount=0,
            )
            songs = result["searchResult3"].get("song", [])
            if not songs:
                if not offset:
                    raise Failure(422, "empty_scan")
                break
            before = len(seen)
            for song in songs:
                sid = _sid(song)
                if sid in seen:
                    continue
                seen.add(sid)
                yield sid, song
            if before == len(seen):
                raise Failure(422, "repeated_page")
            offset += len(songs)
            if offset >= 1000000:
                raise Failure(422, "scan_limit")
            await asyncio.sleep(0.25)
        if kind == "full":
            old = await self.db(
                lambda db: [
                    r[0]
                    for r in db.execute(
                        "SELECT sid FROM tracks WHERE scope=?", (scope,)
                    )
                ]
            )
            for sid in old:
                if sid not in seen:
                    yield sid, None

    async def _investigate(self, cfg, scope, client, auth, song):
        sid = _sid(song)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(cfg)),
            base_url="http://gateway",
        ) as gateway:
            resources = {}
            for label, c in (("直连", client), ("网关", gateway)):
                for name, status in (await _resources(c, auth, song)).items():
                    resources[label + " " + name] = status
                try:
                    result = await _request(
                        c,
                        auth,
                        "search3",
                        query=song.get("title", ""),
                        artistCount=0,
                        albumCount=0,
                        songCount=100,
                    )
                    hit = next(
                        s
                        for s in result["searchResult3"]["song"]
                        if str(s["id"]) == sid
                    )
                    await self.db(
                        _put,
                        scope,
                        sid,
                        "search3" if c is client else "网关搜索",
                        hit,
                        _identity(hit),
                    )
                except READ_ERRORS:
                    resources[label + " search3"] = "未验证"
            try:
                item = (await _request(gateway, auth, "getSong", id=sid))["song"]
                if _sid(item) != sid:
                    raise Failure(409, "song_mismatch")
                await self.db(_put, scope, sid, "网关详情", item, _identity(item))
            except READ_ERRORS:
                resources["网关 getSong"] = "未验证"
            await self.db(_put, scope, sid, "资源", resources)

    async def _invalidate(self, scope, sid, *sources):
        # 旧观察值保留，重新核验成功后才恢复统计。
        await self.sql(
            "UPDATE observations SET verified=0 WHERE track=(SELECT id FROM tracks WHERE scope=? AND sid=?) AND source IN (SELECT value FROM json_each(?))",
            scope,
            sid,
            json.dumps(sources),
        )

    async def _item(self, cfg, scope, kind, client, auth, sid, hit, meter):
        if kind == "probe":
            await self._invalidate(
                scope, sid, "原曲", "资源", "网关详情", "网关搜索", "search3", "getSong"
            )
        elif kind == "tags":
            await self._invalidate(scope, sid, "原曲")

        if hit:
            if kind == "incremental":
                old = await self.db(
                    lambda db: db.execute(
                        "SELECT value,identity FROM observations JOIN tracks ON tracks.id=track WHERE scope=? AND sid=? AND source='search3' AND verified=1 AND EXISTS(SELECT 1 FROM observations o WHERE o.track=tracks.id AND o.source='getSong' AND o.verified=1)",
                        (scope, sid),
                    ).fetchone()
                )

                if (
                    old
                    and json.loads(old[0]) == clean(hit)
                    and old[1] == _identity(hit)
                ):
                    return
            if not await self.db(_put, scope, sid, "search3", hit, _identity(hit)):
                raise Failure(409, "identity_changed")
        try:
            song = (await _request(client, auth, "getSong", id=sid))["song"]
        except Exception:
            await self._invalidate(scope, sid, "getSong")
            raise
        if _sid(song) != sid:
            raise Failure(409, "song_mismatch")
        if not await self.db(_put, scope, sid, "getSong", song, _identity(song)):
            raise Failure(409, "identity_changed")
        if kind == "probe":
            await self._investigate(cfg, scope, client, auth, song)
            await self._checkpoint(cfg)
        if kind not in ("tags", "probe"):
            return
        path = cfg.remote(song.get("path"))
        size = song.get("size")
        if type(size) != int or size <= 0:
            raise Failure(422, "unknown_size")
        ext = path[-1].rsplit(".", 1)[-1].lower()
        if ext not in ("mp3", "flac", "m4a"):
            raise Failure(422, "unsupported_format")
        deadline = time.monotonic() + 30
        async with asyncio.timeout(30):
            url = await cloud.resolve(cfg, path, size, tags.UA)
            await cloud.validate(url, cfg.playback.cdn_hosts)
        await self._checkpoint(cfg)
        values = await asyncio.to_thread(tags.extract, url, size, ext, meter, deadline)
        if not await self.db(_put, scope, sid, "原曲", values, _identity(song)):
            raise Failure(409, "identity_changed")

    async def _run(self, cfg, scope, kind, auth, ids):
        status, error = "完成", ""
        streak = 0

        async def selected():
            for sid in ids:
                yield sid, None

        try:
            async with httpx.AsyncClient(
                base_url=cfg.server.upstream,
                trust_env=False,
                timeout=cfg.server.timeout_seconds,
            ) as client:
                items = (
                    selected() if ids else self._scan(cfg, scope, kind, client, auth)
                )
                async for sid, hit in items:
                    await self._checkpoint(cfg)
                    meter = [0]
                    try:
                        await self._item(
                            cfg, scope, kind, client, auth, sid, hit, meter
                        )
                        streak = 0
                    except Exception as exc:
                        reason = _error(exc)
                        if reason in ("cancelled", "config_changed"):
                            raise
                        if reason == "song_missing":
                            await self.sql(
                                "UPDATE tracks SET review=1 WHERE scope=? AND sid=?",
                                scope,
                                sid,
                            )
                        await self.sql(
                            "INSERT INTO failures VALUES(?,?,?)", self.task, sid, reason
                        )
                        status = "部分失败"
                        streak += 1
                    await self.sql(
                        "UPDATE tasks SET done=done+1,bytes=bytes+? WHERE id=?",
                        meter[0],
                        self.task,
                    )
                    if (
                        streak >= 5
                        and not self.cancelled
                        and (not ids or sid != ids[-1])
                    ):
                        self.gate.clear()
                        await self.sql(
                            "UPDATE tasks SET status='暂停',error='连续失败' WHERE id=?",
                            self.task,
                        )
                        await self._checkpoint(cfg)
                        streak = 0
                    await asyncio.sleep(0.5 if ids else 0.05)
                await self._checkpoint(cfg)
        except asyncio.CancelledError:
            status = "中断"
        except Exception as exc:  # noqa: BLE001 - 任务边界仅公开脱敏错误分类。
            error = _error(exc)
            status = "已取消" if error == "cancelled" else "失败"
        try:
            await self.sql(
                "UPDATE tasks SET status=?,error=? WHERE id=?", status, error, self.task
            )
        except (Failure, sqlite3.Error, OSError):
            self.catalog.started = False
