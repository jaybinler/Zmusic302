"""管理员扫描、被动采集与单曲调查。任务凭据仅在运行期间保留。"""

import asyncio
import json
import re
import sqlite3
import time
from typing import Literal
from xml.etree import ElementTree

import httpx
from mutagen import MutagenError
from pydantic import Field

from . import audit, cloud, companions, quality, tags, workspace
from . import investigation as inv
from . import review as corrections
from .catalog import FIELDS, Catalog, _index_dir, _put, clean, detail
from .credentials import MusicAuth
from .diagnostics import _params
from .gateway import create_app
from .settings import Failure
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


class Command(MusicAuth):
    """管理端命令仅接受曲目 ID 和白名单动作。"""

    action: Literal[
        "list",
        "jobs",
        "compareScan",
        "scanDetail",
        "albumList",
        "preferences",
        "inbox",
        "inboxCounts",
        "cancelDispatch",
        "detail",
        "report",
        "full",
        "incremental",
        "tags",
        "probe",
        "search",
        "retry",
        "pause",
        "resume",
        "cancel",
        "check",
        "backup",
        "restore",
        "observe",
        "restart",
        "albums",
        "decide",
        "preview",
        "issues",
        "differences",
        "estimate",
        "cleanup",
        "companions",
        "sequences",
        "insights",
        "coverage",
        "covers",
        "export",
        "stages",
        "corrections",
        "reparse",
        "undo_corrections",
        "review_decision",
        "review_batch",
    ]
    fields: list[str] = Field(default_factory=list, max_length=8)
    request_id: str = Field(default="", pattern=r"^[a-f0-9]{0,64}$")
    auto_fill: bool = False
    album_search: bool = False
    mode: Literal["strict", "smart", "relaxed"] = "smart"
    queue: Literal[
        "待复核", "待补查", "等待重试", "重试已结束", "来源不可用", "无匹配"
    ] = "待复核"
    completed: bool = False
    score: int = Field(default=0, ge=0, le=100)
    album_key: str = Field(default="", max_length=64)
    gaps_only: bool = False
    keys: list[str] = Field(default_factory=list, max_length=100)
    inspect_id3: bool = False
    stage: str = ""
    reason: str = ""
    fmt: str = ""
    host: str = ""
    target: str = "getSong"
    part: Literal["cover", "lrc", "both"] = "both"
    before: int = Field(default=0, ge=0, le=2**63 - 1)
    latest: bool = False
    sources: list[str] = Field(default_factory=list, max_length=10)
    source: str = ""
    duplicates_only: bool = False
    batch: bool = False
    token: str = ""
    local: bool = False
    sidecars: bool = False
    accept: bool = False
    scope: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")
    ids: list[str] = Field(default_factory=list, max_length=100)
    tid: int = Field(default=0, ge=0, le=2**63 - 1)
    q: str = Field(default="", max_length=128)
    sid: str = Field(default="", max_length=256)
    change: Literal["", "新增", "变化", "未变化", "重新核实"] = ""
    missing: str = ""
    required_fields: list[str] = Field(default_factory=list, max_length=9)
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
    if isinstance(exc, MutagenError):
        return "invalid_audio"
    if isinstance(exc, OSError):
        return "file_read_failed"
    return "read_failed"


async def _request(client, auth, route, **args):
    async with client.stream(
        "GET",
        "/rest/" + route + ".view",
        params={**auth, **args},
        headers={"Accept-Encoding": "identity"},
    ) as r:
        if r.status_code in (401, 403):
            raise Failure(403, "song_denied")
        if r.status_code in (404, 405, 501):
            raise Failure(422, "unsupported")
        if r.status_code != 200:
            raise Failure(502, "read_failed")
        data = bytearray()
        async for chunk in r.aiter_bytes():
            data.extend(chunk)
            if len(data) > 8388608:
                raise Failure(422, "metadata_limit")
        if route == "getCoverArt" and not data.lstrip().startswith(b"{"):
            if not await asyncio.to_thread(companions.image_ok, bytes(data)):
                raise Failure(422, "invalid_image")
            return bytes(data)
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


async def _resources(client, auth, song, extra=None, errors=None):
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
                out[route] = (
                    "可用" if value is True or isinstance(value, bytes) else "无资源"
                )
                if extra is not None and isinstance(value, bytes):
                    extra["image"] = value
            elif route == "getLyrics":
                if extra is not None:
                    extra[route] = value.get("lyrics", {}).get("value") or ""
                out[route] = companions.lyric_type(
                    value.get("lyrics", {}).get("value") or ""
                )
            else:
                entries = [
                    x
                    for x in value.get("lyricsList", {}).get("structuredLyrics", [])
                    if any(line.get("value", "").strip() for line in x.get("line", []))
                ]
                if extra is not None and entries:
                    entry = max(entries, key=lambda x: bool(x.get("synced")))

                    def line_text(line, entry=entry):
                        ms = int(line.get("start") or 0)
                        return (
                            f"[{ms // 60000:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}]"
                            if entry.get("synced")
                            else ""
                        ) + line.get("value", "")

                    extra[route] = "".join(map(line_text, entry["line"]))
                out[route] = (
                    "同步歌词"
                    if any(x.get("synced") for x in entries)
                    else "纯文本"
                    if entries
                    else "无资源"
                )
        except READ_ERRORS as exc:
            if errors is not None and _error(exc) not in (
                "unsupported",
                "song_missing",
            ):
                errors[route] = _error(exc)
            out[route] = {
                "invalid_image": "无效图片",
                "unsupported": "不支持",
                "song_missing": "无资源",
            }.get(_error(exc), "读取失败")
    return out


async def _search(client, auth, song, trace=None):
    title = str(song.get("title") or "")
    normalized = quality.title_query(title)
    queries = dict.fromkeys(
        (title, normalized, (str(song.get("artist") or "") + " " + normalized).strip())
    )
    calls = 0
    for query in queries:
        if not query:
            continue
        seen = set()
        offset = 0
        for _ in range(3):
            if calls:
                await asyncio.sleep(0.2)
            calls += 1
            if trace is not None:
                safe = (
                    query[:128]
                    if not re.search(
                        r"(?i)([:/\\]|token=|password=|cookie|sig=)", query
                    )
                    else "已隐藏"
                )
                trace.append(f"关键词 {safe} · 偏移 {offset} · 请求异常")
            result = await _request(
                client,
                auth,
                "search3",
                query=query,
                artistCount=0,
                albumCount=0,
                songCount=100,
                songOffset=offset,
            )
            rows = result["searchResult3"].get("song", [])
            page = tuple(str(x["id"]) for x in rows)
            if trace is not None:
                status = (
                    "无结果"
                    if not page
                    else "重复页"
                    if page in seen
                    else "ID 命中"
                    if _sid(song) in page
                    else "同名异曲"
                    if any(x.get("title") == title for x in rows)
                    else "其他结果"
                )
                trace[-1] = f"关键词 {safe} · 偏移 {offset} · {len(page)} 条 · {status}"
            if not page or page in seen:
                break
            seen.add(page)
            if _sid(song) in page:
                return rows[
                    page.index(_sid(song))
                ], "首次命中" if calls == 1 else "回查命中"
            offset += len(page)
    raise Failure(404, "未命中 ID")


class Library:
    """按配置快照隔离后台任务，不在播放请求中等待资料库。"""

    def __init__(self, runtime):
        self.rt = runtime
        self.catalog = Catalog(runtime.store.path.parent)
        self.queue = asyncio.Queue(32)
        self.job = None
        self.batch_job = None
        self.trial_job = None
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

    async def test_account(self, user, password):
        """用当前上游的认证接口验证双方凭据，不保存测试内容。"""
        cfg = self.rt.cfg
        try:
            async with (
                asyncio.timeout(cfg.server.timeout_seconds),
                httpx.AsyncClient(
                    base_url=cfg.server.upstream,
                    trust_env=False,
                    timeout=cfg.server.timeout_seconds,
                ) as client,
            ):
                await _request(client, _params(user, password), "getMusicFolders")
        except Failure:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise Failure(504, "timeout") from None
        except READ_ERRORS:
            raise Failure(502, "upstream_error") from None

    async def execute(self, cmd):
        """管理端唯一命令入口，互斥保护启动与恢复。"""
        a = cmd.action
        if a in (
            "jobs",
            "compareScan",
            "scanDetail",
            "albumList",
            "preferences",
            "inbox",
            "inboxCounts",
            "cancelDispatch",
        ):
            return await self.db(workspace.query, cmd)
        if a == "coverage":
            if not cmd.scope or cmd.tid or cmd.latest or cmd.ids:
                raise Failure(400, "invalid_input")
            return await self.db(quality.coverage, cmd)
        if a == "corrections":
            return await self.db(corrections.overview, cmd)
        if a in ("reparse", "undo_corrections", "review_decision", "review_batch"):
            async with self.control:
                if self.job and not self.job.done():
                    raise Failure(409, "busy")
                return await self.db(corrections.overview, cmd)
        if a == "issues":
            info = await self.db(audit.issues, cmd)
            for row in info["hosts"]:
                row["approved"] = cloud.approved(
                    row["host"], self.rt.cfg.playback.cdn_hosts
                )
            return info
        if a in ("differences", "covers", "insights", "sequences", "stages", "export"):
            fn = {
                "differences": quality.differences,
                "covers": quality.covers,
                "sequences": quality.sequences,
                "insights": quality.insights,
                "stages": audit.stages,
                "export": audit.export,
            }[a]
            if a in ("insights", "covers", "sequences") and (
                cmd.tid or cmd.latest or cmd.ids
            ):
                raise Failure(400, "invalid_input")
            return await self.db(fn, cmd)
        if a in ("estimate", "cleanup"):
            async with self.control:
                if self.job and not self.job.done():
                    raise Failure(409, "busy")
                return await self.db(audit.cleanup, cmd, self.catalog)
        if a in ("albums", "decide"):
            return await self.db(inv.albums, cmd)
        if a == "preview" or cmd.batch:
            if cmd.missing and cmd.missing not in FIELDS:
                raise Failure(400, "invalid_input")
            selected = await self.db(
                self.catalog.overview,
                cmd.scope,
                cmd.q,
                cmd.missing,
                cmd.review,
                0,
                cmd.source,
                True,
                cmd.album_key,
                cmd.gaps_only,
            )
            if cmd.name in ("cover", "lrc", "both"):
                selected = await self.db(
                    audit.without_resource, cmd.scope, selected, cmd.name
                )
            token = digest(cmd.scope, selected)
            if a == "preview":
                return {"count": len(selected), "token": token}
            if (
                not cmd.scope
                or cmd.token != token
                or a not in ("probe", "tags", "companions")
            ):
                raise Failure(409, "selection_changed")
            cmd.ids = selected
        if a == "list":
            if cmd.missing and cmd.missing not in FIELDS:
                raise Failure(400, "invalid_input")
            bound = ""
            if getattr(self.rt, "vault", None):
                origin = self.rt.cfg.server.upstream
                saved = self.rt.vault.status(origin)
                if saved["state"] == "ready":
                    bound = _scope(
                        self.rt.cfg, self.rt.vault.read(origin, saved["version"])[0]
                    )
            data = await self.db(
                self.catalog.overview,
                cmd.scope or bound,
                cmd.q,
                cmd.missing,
                cmd.review,
                cmd.page,
                cmd.source,
                False,
                cmd.album_key,
                cmd.gaps_only,
            )
            if bound and bound not in data["scopes"]:
                data["scopes"].append(bound)
            return dict(
                **data,
                bound=bound,
                dropped=self.dropped,
                active=self.job is not None and not self.job.done(),
                paused=not self.gate.is_set(),
            )
        if a == "detail":
            return await self.db(detail, cmd.scope, cmd.tid)
        if a == "report":
            return await self.db(inv.analyze, cmd)
        if a == "observe":
            return await self.db(_observe, cmd)
        async with self.control:
            busy = self.job and not self.job.done()
            if a in ("cancel", "pause", "resume"):
                if not busy:
                    raise Failure(409, "no_task")
                if cmd.tid and (cmd.tid != self.task or not cmd.scope):
                    raise Failure(409, "no_task")
                if cmd.scope and not await self.db(
                    lambda db: db.execute(
                        "SELECT 1 FROM tasks WHERE scope=? AND id=?",
                        (cmd.scope, self.task),
                    ).fetchone()
                ):
                    raise Failure(409, "scope_mismatch")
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
                if a == "restore" and any(
                    j and not j.done() for j in (self.batch_job, self.trial_job)
                ):
                    raise Failure(409, "busy")
                self.restoring = a == "restore"
                try:
                    if self.restoring:
                        await self.queue.join()
                        if hasattr(self, "invalidate_online"):
                            self.invalidate_online()
                    return await self.db(self.catalog.maintain, a, cmd.name)
                finally:
                    self.restoring = False
            user, password = cmd.resolve(self.rt)
            cfg = self.rt.cfg
            scope = _scope(cfg, user)
            if a in ("full", "incremental") and cmd.ids:
                raise Failure(400, "invalid_input")
            if any(not sid or len(sid) > 256 or "://" in sid for sid in cmd.ids):
                raise Failure(400, "invalid_input")
            self.options = {
                "local": cmd.local,
                "inspect_id3": cmd.inspect_id3,
                "sidecars": cmd.sidecars or a == "companions",
                "part": cmd.part,
                "range": "跨页筛选" if cmd.batch else "指定曲目" if cmd.ids else "全库",
                "field": cmd.missing if cmd.missing in FIELDS else "",
                "source": cmd.source
                if cmd.source
                in (*FIELDS, "原曲", "getSong", "search3", "网关搜索", "网关详情")
                else "",
                "keyword": bool(cmd.q),
                "resource": cmd.name if cmd.name in ("cover", "lrc", "both") else "",
                "review": cmd.review,
            }
            restart = a == "restart"
            if cmd.scope and scope != cmd.scope:
                raise Failure(400, "scope_mismatch")
            if a in ("full", "incremental") and cmd.request_id:
                existing = await self.db(
                    workspace.previous, scope, "scan", cmd.request_id
                )
                if existing:
                    return {"scope": scope, "id": existing}
                self.options["requestId"] = cmd.request_id
            if a in ("full", "incremental") and (
                cmd.auto_fill or "auto_fill" not in cmd.model_fields_set
            ):
                pref = await self.db(workspace.preferences, scope)
                if cmd.auto_fill or pref["auto"]:
                    if not set(pref["sources"]) - {"caa"}:
                        raise Failure(409, "source_disabled")
                    self.options.update(
                        autoFill=True,
                        mode=pref["mode"],
                        albumSearch=pref["albumSearch"],
                        fields=pref["fields"],
                        sources=pref["sources"],
                    )
            if restart:
                a, cmd.ids, self.options = await self.db(inv.restart, scope, cmd.tid)
                self.task = cmd.tid
            if a == "retry":
                a, cmd.ids, self.options = await self.db(
                    audit.retry, cmd, scope, cfg.playback.cdn_hosts
                )
            if a in ("tags", "probe", "companions", "search") and (
                not cmd.ids or cmd.scope and cmd.scope != scope
            ):
                raise Failure(400, "scope_mismatch")
            if not restart:
                self.options.update(
                    count=len(set(cmd.ids)),
                    audio_limit=8388608 if a in ("tags", "probe") else 0,
                    extra_limit=8388608 if self.options.get("sidecars") else 0,
                )
                self.task = await self.db(
                    inv.prepare, scope, a, list(dict.fromkeys(cmd.ids)), self.options
                )
            self.resuming = restart
            self.cancelled = False
            self.gate.set()
            self.job = asyncio.create_task(
                self._run(
                    cfg,
                    scope,
                    a,
                    _params(user, password),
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
            page = {}
            for song in songs:
                sid = _sid(song)
                if sid in seen:
                    continue
                seen.add(sid)
                page[sid] = song
            if not page:
                raise Failure(422, "repeated_page")
            pending = (
                await self.db(
                    inv.discover,
                    self.task,
                    scope,
                    {sid: (clean(song), _identity(song)) for sid, song in page.items()},
                    kind == "incremental",
                )
                if getattr(self, "task", 0)
                else dict.fromkeys(page, "")
            )
            for sid, song in page.items():
                if sid in pending:
                    self.change = pending[sid]
                    yield sid, song
            offset += len(songs)
            if offset >= 1000000:
                raise Failure(422, "scan_limit")
            await asyncio.sleep(0.25)
        if getattr(self, "task", 0):
            for sid in await self.db(inv.remaining, self.task, scope, kind == "full"):
                self.change = ""
                yield sid, None

    async def _save(self, scope, sid, source, data, identity=None):
        current = data
        if source == "资源" and self.record.get("preserved"):
            current = {**self.record["preserved"], **data}
        if not await self.db(_put, scope, sid, source, current, identity):
            raise Failure(409, "identity_changed")
        self.record["values"][source] = (
            dict(data)
            if source in ("资源", "歌词指纹", "标签证据", "搜索证据")
            else clean(data)
        )
        return True

    async def _investigate(self, cfg, scope, client, auth, song, search_only=False):
        sid = _sid(song)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(cfg)),
            base_url="http://gateway",
        ) as gateway:
            resources = {}
            traces = {}
            for label, c in (("直连", client), ("网关", gateway)):
                if not search_only:
                    extra = {}
                    failures = {}
                    for name, status in (
                        await _resources(c, auth, song, extra, failures)
                    ).items():
                        resources[label + " " + name] = status
                        if status in ("读取失败", "无效图片"):
                            self.record["errors"][label + " " + name] = failures.get(
                                name, status
                            )
                    if label == "直连":
                        image = extra.pop("image", None)
                        await self.db(audit.cache_cover, scope, sid, image)
                        await self._save(
                            scope,
                            sid,
                            "歌词指纹",
                            {
                                k: quality.lyric_signature(v)
                                for k, v in extra.items()
                                if v
                            },
                        )
                stage = label + " search3"
                try:
                    traces[label] = []
                    hit, outcome = await _search(c, auth, song, traces[label])
                    await self._save(
                        scope,
                        sid,
                        "search3" if c is client else "网关搜索",
                        hit,
                        _identity(hit),
                    )
                    self.record["stages"][stage] = outcome
                except READ_ERRORS as exc:
                    resources[stage] = _error(exc)
                    self.record["errors"][stage] = _error(exc)
            await self._save(
                scope,
                sid,
                "搜索证据",
                {
                    **{k: "；".join(v) or "无查询词" for k, v in traces.items()},
                    **({"模式": "独立回查"} if search_only else {}),
                },
            )
            if search_only:
                await self._merge(
                    scope, sid, "资源", resources, ["直连 search3", "网关 search3"]
                )
                return
            try:
                item = (await _request(gateway, auth, "getSong", id=sid))["song"]
                if _sid(item) != sid:
                    raise Failure(409, "song_mismatch")
                await self._save(scope, sid, "网关详情", item, _identity(item))
            except READ_ERRORS as exc:
                resources["网关 getSong"] = _error(exc)
                self.record["errors"]["网关 getSong"] = _error(exc)
            await self._save(scope, sid, "资源", resources)

    async def _merge(self, scope, sid, source, data, keys):
        previous = await self.db(
            lambda db: db.execute(
                "SELECT value FROM observations JOIN tracks ON track=tracks.id WHERE scope=? AND sid=? AND source=? AND verified=1",
                (scope, sid, source),
            ).fetchone()
        )
        old = json.loads(previous[0]) if previous else {}
        for k in keys:
            old.pop(k, None)
        await self.db(_put, scope, sid, source, {**old, **data})
        self.record["values"][source] = data
        return json.loads(previous[0]) if previous else {}

    async def _companions(self, cfg, scope, sid, path, meter):
        part = self.options.get("part", "both")
        self.record["active"] = "伴随"
        states, files = await companions.inspect_files(
            cfg, path, meter, self.options["local"], part, self.rt.store, self.record
        )
        for name, v in states.items():
            if v in ("读取失败", "编码异常", "无效或超限"):
                self.record["errors"][name] = v
        await self._merge(
            scope,
            sid,
            "伴随",
            files,
            [k for k, p in (("lyrics", "cover"), ("coverArt", "lrc")) if part != p],
        )
        before = await self._merge(
            scope,
            sid,
            "资源",
            states,
            list(states) + ["伴随"] + (["伴随图片明细"] if part != "lrc" else []),
        )

        if (
            states.get("伴随封面") == "可用"
            and before.get("直连 getCoverArt") in ("缺少引用", "无效图片", "无资源")
            and not any("封面" in k and v == "可用" for k, v in before.items())
        ):
            self.record["stages"]["新增覆盖封面"] = "成功"
        checked = [
            v for k, v in before.items() if "Lyrics" in k or k in ("内嵌歌词", "LRC")
        ]
        if (
            states.get("LRC") in ("同步歌词", "纯文本")
            and checked
            and all(v == "无资源" for v in checked)
        ):
            self.record["stages"]["新增覆盖歌词"] = "成功"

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
            if not self.options.get("sidecars"):
                previous = await self.db(
                    lambda db: db.execute(
                        "SELECT value FROM observations JOIN tracks ON track=tracks.id WHERE scope=? AND sid=? AND source='资源' AND verified=1",
                        (scope, sid),
                    ).fetchone()
                )
                if previous:
                    self.record["preserved"] = {
                        k: v
                        for k, v in json.loads(previous[0]).items()
                        if k in ("LRC", "伴随封面", "伴随图片明细")
                    }
            self.record["verified_raw"] = await self.db(
                lambda db: db.execute(
                    "SELECT value FROM observations JOIN tracks ON track=tracks.id WHERE scope=? AND sid=? AND source='原曲' AND verified=1",
                    (scope, sid),
                ).fetchone()
            )
            await self._invalidate(
                scope,
                sid,
                "原曲",
                "资源",
                "歌词指纹",
                "标签证据",
                "搜索证据",
                "网关详情",
                "网关搜索",
                "search3",
                "getSong",
            )

        if kind == "search":
            row = await self.db(
                lambda db: db.execute(
                    "SELECT value FROM observations JOIN tracks ON track=tracks.id WHERE scope=? AND sid=? AND source='getSong' AND verified=1 AND review=0",
                    (scope, sid),
                ).fetchone()
            )
            if not row:
                raise Failure(409, "missing_verified_detail")
            song = dict(json.loads(row[0]), id=sid)
            self.record["values"]["getSong"] = clean(song)
            await self._invalidate(scope, sid, "search3", "网关搜索", "搜索证据")
            await self._investigate(cfg, scope, client, auth, song, True)
            return
        if hit:
            if kind == "incremental" and self.record.get("change") == "未变化":
                old = await self.db(
                    lambda db: db.execute(
                        "SELECT value,identity,tracks.id FROM observations JOIN tracks ON tracks.id=track WHERE scope=? AND sid=? AND tracks.review=0 AND source='search3' AND verified=1 AND EXISTS(SELECT 1 FROM observations o WHERE o.track=tracks.id AND o.source='getSong' AND o.verified=1)",
                        (scope, sid),
                    ).fetchone()
                )

                if (
                    old
                    and json.loads(old[0]) == clean(hit)
                    and old[1]
                    and old[1] == _identity(hit)
                ):
                    await self.db(_index_dir, scope, old[2], hit)
                    self.record["state"] = "跳过"
                    return
                self.record["change"] = "重新核实"
            await self._save(scope, sid, "search3", hit, _identity(hit))
        try:
            song = (await _request(client, auth, "getSong", id=sid))["song"]
        except Exception:
            await self._invalidate(scope, sid, "getSong")
            raise
        if _sid(song) != sid:
            raise Failure(409, "song_mismatch")
        await self._save(scope, sid, "getSong", song, _identity(song))
        match = re.match(
            r"^(\d{1,3})[ .、_-]", str(song.get("path", "")).rsplit("/", 1)[-1]
        )
        await self._save(scope, sid, "文件序号", {"track": match[1]} if match else {})
        if kind == "companions":
            self.record["active"] = "伴随"
            path = cfg.remote(song.get("path"))
            self.record["fmt"] = (
                path[-1].rsplit(".", 1)[-1].lower()[:10] if "." in path[-1] else "-"
            )
            await self._companions(cfg, scope, sid, path, meter)
            return
        if kind == "probe":
            suffix = str(song.get("path") or "").rsplit(".", 1)[-1].lower()
            if re.fullmatch("[a-z0-9]{1,10}", suffix):
                self.record["fmt"] = suffix
            await self._investigate(cfg, scope, client, auth, song)
            await self._checkpoint(cfg)
        if kind not in ("tags", "probe"):
            return
        self.record["active"] = "原曲"
        path = cfg.remote(song.get("path"))
        size = song.get("size")
        if type(size) != int or size <= 0:
            raise Failure(422, "unknown_size")
        ext = path[-1].rsplit(".", 1)[-1].lower()
        self.record["fmt"] = ext if re.fullmatch("[a-z0-9]{1,10}", ext) else "-"
        if ext not in ("mp3", "flac", "m4a"):
            raise Failure(422, "unsupported_format")
        local = self.options["local"]
        extra = (True,) if self.options.get("inspect_id3") else ()
        if local:
            values = await asyncio.to_thread(
                companions.local_tags, path, size, ext, meter, *extra
            )
        else:
            deadline = time.monotonic() + 30
            async with asyncio.timeout(30):
                url = await cloud.resolve(cfg, path, size, tags.UA)
                cloud.discover(url, cfg, self.rt.store, "原曲", self.record)
                await cloud.validate(url, cfg.playback.cdn_hosts)
            await self._checkpoint(cfg)
            values = await asyncio.to_thread(
                tags.extract, url, size, ext, meter, deadline, *extra
            )
        evidence = values.pop("_evidence", {})
        if "duration" not in values and "duration" not in evidence:
            evidence["duration"] = (
                "首段未取得可靠 MPEG 时长" if ext == "mp3" else "容器无可用时长"
            )
        if evidence.get("标签异常"):
            if not set(values) - {"duration"}:
                self.record["errors"]["原曲"] = "invalid_audio_tags"
                self.record["state"] = "仅时长成功"
            previous = self.record.get("verified_raw") or await self.db(
                lambda db: db.execute(
                    "SELECT value FROM observations JOIN tracks ON track=tracks.id WHERE scope=? AND sid=? AND source='原曲' AND verified=1",
                    (scope, sid),
                ).fetchone()
            )
            if previous:
                values = {**values, **json.loads(previous[0])}
                evidence["保留"] = "标签异常，已有核实值优先"
                preview = await self.db(
                    lambda db: db.execute(
                        "SELECT assets.* FROM assets JOIN tracks ON track=tracks.id WHERE scope=? AND sid=?",
                        (scope, sid),
                    ).fetchone()
                )
                if preview:
                    values["preview"] = preview[1]
        await self._save(scope, sid, "原曲", values, _identity(song))
        await self._save(scope, sid, "标签证据", evidence)
        if not set(values) - {"duration"}:
            self.record["state"] = (
                "仅时长成功" if evidence.get("标签异常") else "无标签"
            )
        resources = self.record["values"].get("资源", {}).copy()
        resources["内嵌歌词"] = companions.lyric_type(values.get("lyrics", ""))
        resources["内嵌封面"] = values.get(
            "imageStatus", "有" if values.get("coverArt") else "无"
        )
        if values.get("imageCount", 0) > 1:
            resources["内嵌图片数量"] = str(values["imageCount"])
        if self.options["sidecars"]:
            await self._invalidate(scope, sid, "伴随")
            await self._checkpoint(cfg)
            try:
                states, files = await companions.inspect_files(
                    cfg, path, meter, local, "both", self.rt.store, self.record
                )
                resources.update(states)
                if files.get("lyrics") and values.get("lyrics"):
                    resources["歌词对照"] = (
                        "一致"
                        if files["lyrics"].strip() == values["lyrics"].strip()
                        else "内容不同"
                    )
                for k, v in states.items():
                    if v in ("读取失败", "编码异常", "无效或超限"):
                        self.record["errors"][k] = v
                await self._save(scope, sid, "伴随", files, _identity(song))
            except (*READ_ERRORS, OSError) as exc:
                self.record["errors"]["伴随"] = _error(exc)
                resources["伴随"] = "读取失败"
        if kind == "tags":
            previous = await self.db(
                lambda db: db.execute(
                    "SELECT value FROM observations JOIN tracks ON track=tracks.id WHERE scope=? AND sid=? AND source='资源' AND verified=1",
                    (scope, sid),
                ).fetchone()
            )
            if previous:
                old = json.loads(previous[0])
                for key in ["内嵌图片数量", "歌词对照"] + (
                    ["伴随图片明细", "伴随", "LRC", "伴随封面"]
                    if self.options["sidecars"]
                    else []
                ):
                    old.pop(key, None)
                merged = {**old, **resources}
                await self.db(_put, scope, sid, "资源", merged)
                self.record["values"]["资源"] = resources
                return
        await self._save(scope, sid, "资源", resources)

    async def _revalidate(self, cfg, scope, client, auth):
        # 已完成项仅比对上游身份。重扫后发生变化的 ID 进入人工确认。
        completed = await self.db(
            lambda db: db.execute(
                "SELECT w.sid,t.identity FROM work w JOIN tracks t ON t.sid=w.sid AND t.scope=? WHERE task=? AND state IN ('成功','无标签','仅时长成功')",
                (scope, self.task),
            ).fetchall()
        )
        for sid, identity in completed:
            await self._checkpoint(cfg)
            try:
                current = (await _request(client, auth, "getSong", id=sid))["song"]
                changed = _sid(current) != sid or identity != _identity(current)
            except Failure as exc:
                if exc.code != "song_missing":
                    raise
                changed = True
            if changed:
                await self.sql(
                    "UPDATE tracks SET review=1 WHERE scope=? AND sid=?", scope, sid
                )
            await asyncio.sleep(0.05)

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
                if self.resuming and kind not in ("search", "full", "incremental"):
                    await self._revalidate(cfg, scope, client, auth)
                items = (
                    selected() if ids else self._scan(cfg, scope, kind, client, auth)
                )
                async for sid, hit in items:
                    await self._checkpoint(cfg)
                    meter = tags.Meter(lambda: self.cancelled)
                    reason = ""
                    self.record = {
                        "change": self.change if hit else "",
                        "absent": kind in ("full", "incremental")
                        and not ids
                        and hit is None,
                        "fmt": "-",
                        "active": "getSong",
                        "hosts": {},
                        "stages": {
                            "伴随": "未验证"
                            if self.options.get("sidecars")
                            else "未启用",
                            "原曲": "未验证" if kind in ("tags", "probe") else "未启用",
                        },
                        "values": {},
                        "errors": {},
                        "meter": meter,
                        "state": "成功",
                    }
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
                        if self.record["active"] == "原曲" and meter.probe:
                            self.record["values"]["标签证据"] = dict(meter.probe)
                        self.record["errors"][self.record["active"]] = reason
                        status = "部分失败"
                        streak += 1
                    if self.record["errors"] and not reason:
                        reason = next(iter(self.record["errors"].values()))
                        status = "部分失败"
                    await self.db(inv.finish, self.task, sid, self.record, reason)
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
            if status == "完成" and await self.db(
                lambda db: db.execute(
                    "SELECT 1 FROM failures WHERE task=? LIMIT 1", (self.task,)
                ).fetchone()
            ):
                status = "部分失败"
            await self.db(workspace.finish_scan, self.task, status, error)
        except (Failure, sqlite3.Error, OSError):
            self.catalog.started = False
