"""管理端独立 ASGI 应用。内网来源检查不信任代理转发头。"""

import asyncio
import base64
import ipaddress
import sqlite3
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field, ValidationError

from . import drive_trial, metadata_overlay, originals, overlay_store, writeback
from .auth import Auth
from .batch import Batches, BatchRequest
from .cdn import valid_rule
from .cloud import validate
from .copy_check import CopyError
from .credentials import MusicAuth
from .diagnostics import benchmark, diagnose
from .library import Command, Library
from .online import Online
from .online import Request as OnlineRequest
from .scheduler import SERVICES, check, schedule
from .settings import Failure, Model, Settings
from .trials import Trials
from .validation import Request as TrialRequest
from .write_queue import Queue as WriteQueue
from .write_queue import Request as QueueRequest

NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "::1/128",
        "fc00::/7",
    )
)


class Login(Model):
    """仅通过 POST 接受登录信息。"""

    user: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    code: str = Field(default="", max_length=128)
    change: str | None = Field(default=None, max_length=256)


class Account(MusicAuth):
    """账号操作与普通配置隔离，禁止附带上游地址。"""

    action: Literal["save", "clear", "test"]
    revision: str = Field(max_length=64)
    version: str = Field(default="", max_length=64)


class Probe(MusicAuth):
    """受限诊断参数，不接受任意上游 URL。"""

    action: Literal[
        "music",
        "tgtodrive",
        "drive",
        "song",
        "search",
        "directory",
        "benchmark",
        "overlay",
    ]
    query: str = Field(default="", max_length=1024)
    ua: str = Field(default="ZMusic302", pattern=r"^[ -~]{1,512}$")


def _lan(value):
    try:
        ip = ipaddress.ip_address(value)
        return any(ip in net for net in NETWORKS)
    except ValueError:
        return False


def _allowed(request):
    host = request.headers.get("host", "")
    try:
        name = urlsplit("//" + host).hostname
    except ValueError:
        return False
    origin = request.headers.get("origin")
    return (
        request.client
        and _lan(request.client.host)
        and (name == "localhost" or _lan(name))
        and (not origin or origin == request.url.scheme + "://" + host)
        and request.headers.get("sec-fetch-site") not in ("cross-site", "same-site")
        and not any(
            k in request.headers for k in ("forwarded", "x-forwarded-for", "x-real-ip")
        )
    )


def _err(code, status):
    return JSONResponse({"error": code}, status)


def admin_app(runtime, static=None):
    """装配管理员接口和静态资源，完全不注册播放路由。"""

    library = runtime.library = Library(runtime)

    @asynccontextmanager
    async def lifespan(app):
        worker = asyncio.create_task(schedule(runtime))
        consumer = asyncio.create_task(library.consume())
        dispatcher = asyncio.create_task(batches.dispatch())
        writing = asyncio.create_task(queue.dispatch())
        try:
            yield
        finally:
            queue.stopping = True
            for task in (
                writing,
                dispatcher,
                worker,
                consumer,
                library.job,
                batches.job,
                trials.job,
            ):
                if task:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    app = FastAPI(
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,
    )
    store = runtime.store
    auth = Auth(store)
    assets = Path(static or Path(__file__).parent.parent / "web" / "dist")
    public = {"/api/session", "/api/login"}

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if not _allowed(request):
            return _err("lan_only", 403)
        path = request.url.path
        authorization = request.headers.get("authorization", "")
        token = authorization[7:] if authorization.startswith("Bearer ") else ""
        request.state.token = token
        if path.startswith("/api/") and path not in public and not auth.valid(token):
            return _err("login_required", 401)
        if request.method == "POST":
            if (
                request.headers.get("content-type", "").split(";")[0]
                != "application/json"
            ):
                return _err("json_only", 415)
            length = request.headers.get("content-length", "")
            if (
                not length.isdigit()
                or len(length) > 6
                or int(length) > 131072
                or "transfer-encoding" in request.headers
            ):
                return _err("body_limit", 413)
        try:
            response = await call_next(request)
        except Exception:
            return _err("management_error", 500)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
            }
        )
        return response

    @app.exception_handler(Failure)
    async def failure(request, exc):
        if isinstance(exc, CopyError):
            return JSONResponse({"error": exc.code, "problem": exc.detail}, exc.status)
        if exc.code.startswith("acoustid_") and getattr(exc, "retry_after", 0):
            return JSONResponse(
                {"error": exc.code, "retryAfter": exc.retry_after}, exc.status
            )
        return _err(exc.code, exc.status)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return _err("invalid_input", 400)

    @app.exception_handler(ValidationError)
    async def config_problem(request, exc):
        first = exc.errors(include_input=False)[0]
        return JSONResponse(
            dict(
                error="config_invalid",
                field=".".join(map(str, first["loc"])),
                reason=first["msg"][:100],
            ),
            400,
        )

    @app.exception_handler(OSError)
    @app.exception_handler(sqlite3.Error)
    async def unavailable(request, exc):
        return _err("storage_error", 503)

    online = Online(library)
    batches = Batches(online)
    trials = Trials(online)

    @app.post("/api/validation")
    async def validation_command(data: TrialRequest):
        """验证证据和授权仅对当前管理员开放。"""
        return await trials.execute(data)

    @app.post("/api/batch")
    async def batch_command(data: BatchRequest):
        """管理批量补全及待复核任务。"""
        return await batches.execute(data)

    @app.post("/api/online")
    async def online_command(data: OnlineRequest):
        """在现有管理登录与来源检查后操作补全资料。"""
        return await online.execute(data)

    copies = writeback.Service(library)
    queue = WriteQueue(copies)

    @app.post("/api/writeback/queue")
    async def write_queue(data: QueueRequest, request: Request):
        """管理员批量预检、提交和进度控制。"""
        return await asyncio.to_thread(queue.request, data, request.state.token)

    drive_test = drive_trial.Trial()

    @app.get("/api/drive-trial/sample")
    async def drive_sample():
        """提供固定的无音乐静音样本，不访问网盘。"""
        return StreamingResponse(
            iter([drive_trial.SAMPLE]),
            media_type="audio/mpeg",
            headers={
                "Content-Disposition": f'attachment; filename="{drive_trial.FILE}"'
            },
        )

    @app.post("/api/drive-trial")
    async def drive_trial_command(data: drive_trial.Command, request: Request):
        """只对登录管理员开放固定目标的云端验证。"""
        return await drive_test.execute(runtime.cfg, data, request.state.token)

    @app.post("/api/writeback/diagnose")
    async def writeback_diagnose(data: writeback.Diagnose):
        """按当前分区和保存的账号版本诊断单曲，禁止客户端指定文件路径。"""
        return await copies.diagnose(data)

    @app.post("/api/writeback/original")
    async def write_original(data: originals.Command, request: Request):
        """管理员预检和确认单曲写入或恢复。"""
        return await asyncio.to_thread(
            originals.execute, copies, data, request.state.token
        )

    @app.post("/api/writeback")
    async def writeback_command(data: writeback.Request):
        """仅限登录管理端，阻塞文件操作在独立工作线程执行。"""
        return await asyncio.to_thread(copies.execute, data)

    @app.post("/api/library")
    async def library_command(data: Command):
        return await library.execute(data)

    @app.post("/api/overlay")
    async def overlay_settings(data: overlay_store.Preferences):
        """按分区读取和更新播放器接管选项。"""
        if library.restoring:
            raise Failure(409, "busy")
        options = await library.db(overlay_store.settings, data)
        return {
            "flags": options,
            "stats": dict(metadata_overlay.stats(library, data.scope)),
        }

    @app.get("/api/session")
    async def session(request: Request):
        return dict(setup=auth.pending(), authenticated=auth.valid(request.state.token))

    @app.post("/api/login")
    async def login(data: Login):
        if data.change is not None:
            raise Failure(400, "invalid_input")
        return await auth.login(data.user, data.password, data.code)

    @app.post("/api/password")
    async def password(data: Login):
        if data.change is None:
            raise Failure(400, "invalid_input")
        return await auth.login(data.user, data.password, change=data.change)

    @app.post("/api/logout")
    async def logout(request: Request):
        auth.sessions.pop(request.state.token, None)
        return {}

    @app.post("/api/music-account")
    async def music_account(data: Account):
        if data.revision != runtime.generation:
            raise Failure(409, "config_changed")
        if data.action == "test":
            if runtime.diagnostics.locked():
                raise Failure(503, "busy")
            async with runtime.diagnostics:
                await library.test_account(*data.resolve(runtime))
            return {"ok": True}
        if data.saved or data.action == "clear" and (data.user or data.password):
            raise Failure(400, "invalid_input")
        pair = data.resolve(runtime) if data.action == "save" else None
        return runtime.save_account(data.version, pair)

    @app.get("/api/config")
    async def config():
        return runtime.snapshot()

    @app.post("/api/config")
    async def save(data: dict):
        return runtime.save(data.get("config"), data.get("revision"))

    @app.post("/api/preview")
    async def preview(data: dict):
        cfg = Settings.model_validate(data.get("config"))
        return dict(path="/" + "/".join(cfg.remote(data.get("path"))))

    @app.get("/api/stats")
    async def stats(hours: int = 24):
        if hours not in (6, 24, 72):
            raise Failure(400, "invalid_input")
        store.cleanup(runtime.cfg.log_days)
        return {**store.stats(hours), "checking": list(runtime.checking)}

    @app.get("/api/art/{key}")
    async def art(key: str):
        if not runtime.cfg.log_titles or key not in store.art:
            return {"src": None}
        mime, body = store.art[key]
        return {
            "src": "data:" + mime + ";base64," + base64.b64encode(body).decode("ascii")
        }

    @app.get("/api/logs")
    async def logs(
        kind: str = "",
        query: str = "",
        status: int = 0,
        since: int = 0,
        offset: int = 0,
    ):
        return store.logs(
            kind,
            query[:128],
            status,
            since,
            max(offset, 0),
            titles=runtime.cfg.log_titles,
        )

    @app.get("/api/events")
    async def events(request: Request):
        async def stream():
            last = -1
            while (
                auth.valid(request.state.token) and not await request.is_disconnected()
            ):
                if store.revision != last:
                    last = store.revision
                    yield f"data: {last}\n\n"
                else:
                    yield ": alive\n\n"
                await asyncio.sleep(3)

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/api/cache")
    async def cache(query: str = "", offset: int = 0):
        return store.files(query[:256], max(0, offset))

    @app.post("/api/cache")
    async def clear(data: dict):
        key = data.get("key")
        if not isinstance(key, str) or not key:
            raise Failure(400, "missing_id")
        store.clear(key)
        return {}

    @app.post("/api/host")
    async def host(data: dict):
        name = data.get("host", "")
        if not isinstance(name, str) or not name:
            raise Failure(400, "invalid_target")
        if data.get("forget"):
            store.db.execute("DELETE FROM hosts WHERE host=?", (name,))
        elif not valid_rule(name):
            raise Failure(400, "invalid_cdn_rule")
        elif not name.startswith("*."):
            try:
                await asyncio.wait_for(validate("https://" + name + "/", [name]), 5)
            except (ValueError, OSError):
                raise Failure(502, "invalid_target") from None
        return {}

    @app.post("/api/probe")
    async def probe(data: Probe):
        if data.action in SERVICES:
            return await check(runtime, data.action)
        if runtime.diagnostics.locked():
            raise Failure(503, "busy")
        try:
            async with runtime.diagnostics:
                if data.action in ("song", "search", "benchmark", "overlay"):
                    data.user, data.password = data.resolve(runtime)
                if data.action == "benchmark":
                    return await benchmark(runtime, data)
                async with asyncio.timeout(runtime.cfg.server.timeout_seconds):
                    return await diagnose(runtime, data)
        except Failure:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise Failure(504, "timeout") from None
        except Exception:  # noqa: BLE001 - 只返回固定错误码
            raise Failure(502, "upstream_error") from None

    if (assets / "index.html").is_file():

        @app.get("/")
        async def index():
            return FileResponse(assets / "index.html")

        app.mount("/assets", StaticFiles(directory=assets / "assets"))
    return app
