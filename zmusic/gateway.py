"""仅转发已知元数据，媒体请求始终在本地终止。"""

import asyncio
import json
import logging
import time
import uuid
from xml.etree import ElementTree

import httpx
from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException

from . import cloud
from .admission import Admission
from .flights import Flights
from .settings import Failure
from .storage import digest
from .trace import describe, measure, route_label, timed

MEDIA = {"stream", "download"}
META = {
    "ping",
    "getLicense",
    "getOpenSubsonicExtensions",
    "getScanStatus",
    "getMusicFolders",
    "getIndexes",
    "getArtists",
    "getArtist",
    "getArtistInfo",
    "getArtistInfo2",
    "getAlbum",
    "getAlbumInfo",
    "getAlbumInfo2",
    "getAlbumList",
    "getAlbumList2",
    "getMusicDirectory",
    "getGenres",
    "getVideos",
    "getSongsByGenre",
    "getSong",
    "getRandomSongs",
    "search",
    "search2",
    "search3",
    "getCoverArt",
    "getLyrics",
    "getLyricsBySongId",
    "getPlaylists",
    "getPlaylist",
    "createPlaylist",
    "updatePlaylist",
    "deletePlaylist",
    "getStarred",
    "getStarred2",
    "star",
    "unstar",
    "scrobble",
    "getSimilarSongs",
    "getSimilarSongs2",
    "getTopSongs",
    "getUser",
    "getPlayQueue",
    "savePlayQueue",
    "getBookmarks",
    "createBookmark",
    "deleteBookmark",
    "setRating",
}
COMMON = ("u", "v", "c")
AUTH = (*COMMON, "t", "s", "p")
LOG = logging.getLogger("zmusic")


_IMAGES = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/jpg"}


def _auth_mode(params):
    """仅返回固定分类，编码密码保持原样交给极音乐校验。"""
    if "apiKey" in params:
        return "invalid"
    if "p" in params:
        if "t" in params or "s" in params:
            return "invalid"
        password = params["p"]
        if not password:
            return "missing"
        if password.startswith("enc:"):
            raw = password[4:]
            if (
                not raw
                or len(raw) % 2
                or any(ch not in "0123456789abcdefABCDEF" for ch in raw)
            ):
                return "invalid"
            return "encoded"
        return "password"
    return "token" if params.get("t") and params.get("s") else "missing"


def _image_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return "unknown"


async def _metadata(client, cfg, route, params, trace=None, *, allow_absent=False):
    url = cfg.server.upstream + "/rest/" + route
    async with client.stream(
        "GET", url, params=params, headers={"Accept-Encoding": "identity"}
    ) as r:
        if trace is not None:
            trace["upstreamStatus"] = r.status_code
        if r.status_code in (401, 403):
            raise Failure(401, "unauthorized")
        if allow_absent and r.status_code in (404, 405, 501):
            return None
        if r.status_code == 404 and route.removesuffix(".view") == "getCoverArt":
            raise Failure(404, "cover_missing")
        if r.status_code != 200:
            raise Failure(502, "metadata_status")
        mime = r.headers.get("content-type", "").split(";")[0].strip().lower()
        allowed = {"application/json", "text/json", "application/xml", "text/xml"}
        cover = None
        if route.removesuffix(".view") == "getCoverArt":
            allowed.update(_IMAGES)
            cover = {"declared": mime if mime in allowed else "other"}
            if trace is not None:
                trace["cover"] = cover
        if (
            mime not in allowed
            or "content-disposition" in r.headers
            or "content-range" in r.headers
        ):
            if cover is not None:
                cover["reason"] = "blocked"
            raise Failure(502, "blocked_content")
        body = bytearray()
        async for chunk in r.aiter_bytes():
            body.extend(chunk)
            if len(body) > 8 * 1024 * 1024:
                if cover is not None:
                    cover["reason"] = "limit"
                raise Failure(502, "metadata_limit")
        data = bytes(body)
        if cover is not None:
            cover["bytes"] = len(data)
        if mime.endswith("json"):
            if "subsonic-response" not in json.loads(data):
                raise Failure(502, "invalid_metadata")
        elif mime.endswith("xml"):
            if (
                b"<!DOCTYPE" in data.upper()
                or ElementTree.fromstring(data).tag.split("}")[-1]
                != "subsonic-response"
            ):
                raise Failure(502, "invalid_metadata")
        else:
            mime = cover["actual"] = _image_type(data)
            if mime == "unknown":
                cover["reason"] = "unknown" if data else "empty"
                raise Failure(502, "invalid_cover")
        return Response(data, media_type=mime)


@timed("lookup")
async def lookup(client, cfg, params, details=None, library=None):
    """以请求者身份读取歌曲，拒绝业务错误、错曲和不完整记录。"""
    if not params.get("id"):
        raise Failure(400, "missing_id")
    mode = _auth_mode(params)
    trace = details.get("trace") if details else None
    if trace is not None:
        trace["authMode"] = mode
    if mode == "invalid":
        raise Failure(400, "invalid_auth")
    if mode == "missing" or not all(params.get(k) for k in COMMON):
        raise Failure(401, "missing_auth")
    credentials = ("t", "s") if mode == "token" else ("p",)
    query = {k: params[k] for k in (*COMMON, *credentials, "id")}
    query["f"] = "json"
    response = await _metadata(client, cfg, "getSong.view", query, trace)
    result = json.loads(response.body)["subsonic-response"]
    if result.get("status") != "ok":
        if str(result.get("error", {}).get("code")) == "70":
            raise Failure(404, "song_missing")
        raise Failure(401, "song_denied")
    song = result["song"]
    if str(song["id"]) != params["id"] or song.get("isDir") or song.get("isVideo"):
        raise Failure(409, "song_mismatch")
    size = song.get("size")
    if type(size) is not int or size <= 0:
        raise Failure(409, "unknown_size")
    remote = cfg.remote(song.get("path"))
    if library:
        library.offer(cfg, params["u"], "浏览", song)
    if details is not None:
        details["song"] = digest(str(song["id"]))[:12]
        if trace is not None and song.get("coverArt"):
            trace["artKey"] = digest(str(song["coverArt"]))[:12]
        if cfg.log_titles or details.get("diagnostic"):
            details["title"] = str(song.get("title") or "")[:160]
            if "trace" in details:
                meta = {
                    k: str(song[k])[:160] for k in ("artist", "album") if song.get(k)
                }
                meta.update(size=size, filename=song["path"].rsplit("/", 1)[-1][:180])
                if song.get("coverArt"):
                    meta["art"] = digest(str(song["coverArt"]))
                details["trace"]["track"] = meta
    return remote, size


async def _dispatch(
    request, route, cfg, transport, resolver, runtime, details, flights, admission
):
    name = route.removesuffix(".view")
    if name not in MEDIA | META:
        raise Failure(404, "unknown_route")
    params = request.query_params
    if len(request.scope["query_string"]) > 16384:
        raise Failure(400, "query_limit")
    if name == "getCoverArt":
        details["trace"]["authMode"] = _auth_mode(params)
        if params.get("id"):
            details["trace"]["artKey"] = digest(params["id"])[:12]
    async with httpx.AsyncClient(
        timeout=cfg.server.timeout_seconds,
        trust_env=False,
        transport=transport,
        follow_redirects=False,
    ) as client:
        if name in META:
            from . import metadata_overlay as overlay

            library = getattr(runtime, "library", None)
            virtual = name == "getCoverArt" and params.get("id", "").startswith(
                overlay.covers.PREFIX
            )
            if virtual:
                result = await overlay.apply(
                    client, cfg, library, name, params, None, details
                )
                if result is None:
                    raise Failure(404, "cover_inactive")
                return result
            response = await _metadata(
                client,
                cfg,
                route,
                params.multi_items(),
                details["trace"],
                allow_absent=bool(library and name in overlay.LYRICS | {overlay.EXT}),
            )
            if (
                library
                and name in ("getSong", "search3", "getAlbum")
                and len(params.getlist("u")) == 1
            ):
                library.offer(cfg, params.get("u"), name, response.body)
            if (
                name == "getCoverArt"
                and runtime
                and runtime.cfg is cfg
                and cfg.log_titles
                and len(params.getlist("id")) == 1
                and params.get("id")
                and response.media_type in _IMAGES
                and len(response.body) <= 262144
            ):
                runtime.store.remember_art(
                    digest(params["id"]), response.media_type, response.body
                )
            if library:
                response = await overlay.apply(
                    client, cfg, library, name, params, response
                )
            if response is None:
                raise Failure(502, "metadata_status")
            return response
        if len(params.multi_items()) != len(params):
            raise Failure(400, "duplicate_parameter")
        # Always redirect to the original file, ignoring format and maxBitRate.
        # A static URL supports byte ranges, but cannot seek by seconds.
        if params.get("timeOffset", "0") not in ("", "0"):
            raise Failure(400, "unsupported_time_offset")
        ua = request.headers.get("user-agent", "")
        if not ua or not ua.isascii() or not ua.isprintable() or len(ua) > 1024:
            raise Failure(400, "invalid_user_agent")
        path, size = await lookup(
            client, cfg, params, details, getattr(runtime, "library", None)
        )
    if not cfg.playback.cdn_hosts and not runtime:
        raise Failure(503, "cdn_not_configured")
    # 每个请求都已通过 getSong。盐和令牌可能逐次变化，不参与合并。
    key = (id(cfg), params["u"], params["c"], params["id"], path, size, ua)
    url = await flights.run(
        key,
        lambda: admission.resolve(
            cfg,
            details["trace"],
            lambda: _resolve_checked(cfg, path, size, ua, resolver, runtime, details),
            ua,
        ),
        details["trace"],
    )
    if runtime and runtime.cfg is not cfg:
        raise Failure(409, "config_changed")
    return Response(
        status_code=302, headers={"Location": url, "Referrer-Policy": "no-referrer"}
    )


async def _resolve_checked(cfg, path, size, ua, resolver, runtime, details):
    if runtime:
        url = await resolver(
            cfg,
            path,
            size,
            ua,
            store=runtime.store,
            details=details,
            locks=runtime.locks,
        )
        cloud.discover(url, cfg, runtime.store, "播放")
    else:
        url = await resolver(cfg, path, size, ua)
    await cloud.validate(url, cfg.playback.cdn_hosts)
    return url


def create_app(cfg, transport=None, resolver=cloud.resolve, runtime=None):
    """创建独立网关，限制并发并统一处理脱敏错误。"""
    app = FastAPI(
        docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False
    )
    admission = Admission()
    flights = Flights()

    @app.exception_handler(405)
    async def rejected(request: Request, exc: HTTPException):
        # 保留框架的 405 响应及 Allow 头，不读取请求体。
        if (
            runtime
            and request.url.path.startswith("/rest/")
            and request.method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS")
        ):
            route = request.url.path[6:]
            details = describe(request, route, False)
            runtime.store.record(
                runtime.cfg,
                uuid.uuid4().hex[:16],
                route_label(route),
                False,
                details,
                405,
                "method",
                0,
            )
        return await http_exception_handler(request, exc)

    @app.get("/healthz")
    async def health():
        current = runtime.cfg if runtime else cfg
        return {"status": "alive", "cdn_configured": bool(current.playback.cdn_hosts)}

    @app.api_route("/rest/{route}", methods=["GET", "HEAD"])
    async def gateway(request: Request, route: str):
        rid = uuid.uuid4().hex[:16]
        start = time.monotonic()
        code = "ok"
        name = route.removesuffix(".view")
        media = name in MEDIA
        current = runtime.cfg if runtime else cfg
        details = describe(request, name, media)
        stages = details["trace"]["stages"]
        label = name if name in MEDIA | META else route_label(route)
        try:
            if request.method == "HEAD" and route.removesuffix(".view") not in MEDIA:
                raise Failure(405, "method")
            async with admission.enter(request, media, current, details["trace"]):
                if runtime and current is not runtime.cfg:
                    raise Failure(409, "config_changed")
                async with asyncio.timeout(current.server.timeout_seconds):
                    response = await measure(
                        stages,
                        _dispatch(
                            request,
                            route,
                            current,
                            transport,
                            resolver,
                            runtime,
                            details,
                            flights,
                            admission,
                        ),
                    )
        except Failure as exc:
            status, code = exc.status, exc.code
            if getattr(exc, "retry_after", 0):
                details["trace"]["signWait"] = exc.retry_after
        except (httpx.TimeoutException, TimeoutError):
            status, code = 504, "timeout"
        except Exception:  # noqa: BLE001 - 网关边界统一脱敏，避免回传上游异常中的凭据。
            status, code = 502, "upstream_error"
        if code != "ok":
            response = JSONResponse(
                {"error": code, "request_id": rid}, status_code=status
            )
        if details["trace"].get("signWait"):
            response.headers["Retry-After"] = str(details["trace"]["signWait"])
        response.headers["X-Request-ID"] = rid
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        ms = round((time.monotonic() - start) * 1000)
        if runtime:
            if (
                media
                and current is runtime.cfg
                and code
                in (
                    "session_expired",
                    "invalid_token_file",
                    "token_unavailable",
                    "token_rejected",
                )
            ):
                service = "drive" if code == "session_expired" else "tgtodrive"
                runtime.store.playback_alerts[service] = code
            runtime.store.record(
                runtime.cfg,
                rid,
                label,
                media,
                details,
                response.status_code,
                code,
                ms,
            )
        LOG.info(
            "id=%s status=%d result=%s elapsed_ms=%d method=%s route=%s auth=%s upstream=%s",
            rid,
            response.status_code,
            code,
            ms,
            request.method,
            label,
            details["trace"].get("authMode", "-"),
            details["trace"].get("upstreamStatus", "-"),
        )
        return response

    return app
