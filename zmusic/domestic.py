"""国内平台匿名访问。只传检索词或缓存中的曲目证据，禁止传入凭据与任意资源 URL。"""

import asyncio
import contextlib
import json
import os
import re
import sys
from pathlib import Path

import httpx

from .settings import Failure

SOURCES = {
    "netease": ("网易云音乐", "免登录 · 单曲详情、专辑封面和同步歌词"),
    "qq": ("QQ 音乐", "免登录 · 快速搜索、歌曲 MID、专辑封面和同步歌词"),
    "kugou": ("酷狗音乐", "免登录 · 进程隔离、专辑资料、封面和同步歌词"),
}
_WORKER = Path(__file__).with_name("native_music.py").resolve()
_MAX_OUTPUT = 256 * 1024
_KEYS = ("id", "title", "artist", "album", "release", "duration", "edition")
_HOSTS = {
    "netease": ("music.126.net",),
    "qq": ("gtimg.cn", "gtimg.com", "qpic.cn"),
    "kugou": ("imge.kugou.com", "imgessl.kugou.com"),
}
_ERRORS = {
    "source_restricted",
    "upstream_error",
    "worker_failed",
    "lyric_mismatch",
    "selection_changed",
}


async def _worker(src, query):
    env = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH", "LD_LIBRARY_PATH")
        if k in os.environ
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-B",
        str(_WORKER),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
        limit=32768,
        **({"creationflags": 0x08000000} if os.name == "nt" else {}),
    )
    try:
        proc.stdin.write(json.dumps([src, query], ensure_ascii=False).encode())
        await proc.stdin.drain()
        proc.stdin.close()
        buf = bytearray()
        while block := await proc.stdout.read(16384):
            buf.extend(block)
            if len(buf) > _MAX_OUTPUT:
                raise Failure(502, "worker_limit")
        if await proc.wait() != 0:
            raise Failure(502, "worker_failed")
        result = json.loads(buf)
        if result.get("error") in _ERRORS:
            raise Failure(502, result["error"])
        return result["rows"]
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            # 先排空有上限的管道缓冲，防止退出时 wait 被读端反压阻塞。
            await proc.stdout.read()
            await proc.wait()


async def _qq(query):
    from qqmusic_api import Client
    from qqmusic_api.core.exceptions import LoginError, RatelimitedError

    try:
        async with Client() as client:
            if isinstance(query, str):
                data = await client.search.quick_search(keyword=query)
                return [
                    {"id": x.mid, "title": x.name, "artist": x.singer}
                    for x in data.song.itemlist[:10]
                    if x.mid
                ]
            if "albumSearch" in query:
                data = await client.search.quick_search(keyword=query["albumSearch"])
                return [
                    dict(id=x.mid, title=x.name)
                    for x in data.album.itemlist[:8]
                    if x.mid and x.name
                ]
            if "albumLookup" in query:
                data = await client.album.get_detail(query["albumLookup"])
                songs = []
                if query.get("positions") and data.album.mid == query["albumLookup"]:
                    await asyncio.sleep(1.05)
                    try:
                        listing = await client.album.get_song(data.album.mid, num=100)
                        if listing.album_mid == data.album.mid:
                            songs = [
                                dict(
                                    id=s.mid,
                                    artist=" / ".join(a.name for a in s.singer),
                                    duration=s.interval,
                                    title=s.name,
                                    discNumber=s.index_cd,
                                    track=s.index_album,
                                )
                                for s in listing.song_list[:100]
                                if s.mid and s.name and s.album.mid == data.album.mid
                            ]
                    except (RatelimitedError, LoginError):
                        raise
                    except Exception:  # noqa: BLE001 — 曲序查询不可用时保留已验证的专辑详情。
                        songs = []
                return [
                    dict(
                        id=data.album.mid,
                        title=data.album.name,
                        _image=data.album.cover_url(500) if query.get("art") else "",
                        date=data.album.time_public,
                        albumArtist=" / ".join(a.name for a in data.singers),
                    ),
                    *songs,
                ]
            mid = query["id"]
            song = (await client.song.get_detail(mid)).track
            if song.mid != mid:
                raise Failure(409, "selection_changed")
            album = song.album
            row = {
                "id": mid,
                "title": song.name,
                "artist": " / ".join(x.name for x in song.singer),
                "duration": song.interval,
                "album": album.name,
                "release": album.mid,
                "date": album.time_public or song.time_public,
                "track": song.index_album,
                "discNumber": song.index_cd,
                "_image": album.cover_url(500) if album.mid else "",
            }
            if query.get("_skipLyrics"):
                return [row]
            await asyncio.sleep(1.05)
            try:
                row["lyrics"] = (await client.lyric.get_lyric(mid)).lyric
            except (RatelimitedError, LoginError):
                row["lyricError"] = "source_restricted"
            except Exception:  # noqa: BLE001 — 第三方异常可能含请求参数，仅返回错误分类
                row["lyricError"] = "upstream_error"
            return [row]
    except (RatelimitedError, LoginError):
        raise Failure(403, "source_restricted") from None


def disc_position(value):
    """只转换明确的 CD 或 Disc 编号，不推断未知碟号。"""
    return re.sub(r"(?i)^(?:CD|DISC)\s*0*([1-9]\d{0,2})$", r"\1", value)


def _clean(src, item):
    result = {"source": src}
    for k in (*_KEYS, "track", "discNumber", "date", "albumArtist", "lyrics"):
        value = item.get(k)
        if not value or not isinstance(value, (int, str)):
            continue
        text = str(value).strip()
        if (
            not text
            or len(text) > (32000 if k == "lyrics" else 512)
            or re.search(r"(?i)://|(?:token|cookie|accesskey|password|sig)=", text)
        ):
            continue
        if k == "discNumber":
            text = disc_position(text)
        result[k] = text
    if not re.fullmatch(
        r"[a-zA-Z0-9_-]{1,128}", result.get("id", "")
    ) or not result.get("title"):
        raise Failure(502, "upstream_error")
    if result.get("release") == "0":
        del result["release"]
    if result.get("date"):
        result["year"] = result["date"][:4]
    if result.get("lyrics") and re.search(r"\[\d{1,3}:\d\d", result["lyrics"]):
        result["synced"] = True
    for k in ("lyricError", "coverError"):
        if item.get(k) in _ERRORS:
            result[k] = item[k]
    return result


async def _cover(src, url):
    from .providers import LIMIT, _image

    u = httpx.URL(url)
    if (
        u.scheme not in ("http", "https")
        or u.port not in (443, None)
        or u.userinfo
        or not any(u.host == h or u.host.endswith("." + h) for h in _HOSTS[src])
    ):
        raise Failure(422, "invalid_cover")
    async with (
        httpx.AsyncClient(trust_env=False, follow_redirects=False) as client,
        client.stream(
            "GET", u.copy_with(scheme="https"), headers={"Accept-Encoding": "identity"}
        ) as response,
    ):
        if (
            response.status_code != 200
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise Failure(422, "invalid_cover")
        raw = bytearray()
        async for block in response.aiter_bytes(16384):
            if len(raw) + len(block) > LIMIT:
                raise Failure(422, "cover_limit")
            raw.extend(block)
    return await asyncio.to_thread(_image, raw)


async def _release_cover(src, release, url):
    """同批次同平台同发行的同一封面只下载一次。缓存键不持久化。"""
    from . import fill_stats
    from .storage import digest

    state = fill_stats.context.get()
    if state is None:
        return await _cover(src, url)
    key = "cover:" + digest(src, release, str(url))
    saved = state[0].get(key)
    if saved is not None:
        fill_stats.count(src, "coverHits")
        return saved
    image = await _cover(src, url)
    if not image.get("coverError"):
        state[0].put(key, image)
    return image


async def fetch(src, query, timeout):
    """搜索仅返回有限候选。详情按服务端 ID 获取，图片失败仍允许核实其他字段。"""
    try:
        async with asyncio.timeout(timeout):
            detail = isinstance(query, dict)
            skip_cover = detail and query.get("_skipCover") is True
            if detail and "albumSearch" in query:
                if src not in ("qq", "netease"):
                    raise Failure(400, "invalid_input")
                items = await (_qq(query) if src == "qq" else _worker(src, query))
                return [_clean(src, item) for item in items[:8]]
            if detail and "albumLookup" in query:
                release = query["albumLookup"]
                if src not in ("qq", "netease") or not re.fullmatch(
                    r"[A-Za-z0-9_-]{1,128}", release
                ):
                    raise Failure(400, "invalid_input")
                items = await (_qq(query) if src == "qq" else _worker(src, query))
                if not items or str(items[0].get("id")) != release:
                    raise Failure(409, "selection_changed")
                cleaned = [_clean(src, item) for item in items[:101]]
                if query.get("art") and items[0].get("_image"):
                    try:
                        cleaned[0].update(
                            await _release_cover(src, release, items[0]["_image"]),
                            coverSource=src,
                        )
                    except (
                        Failure,
                        httpx.HTTPError,
                        httpx.InvalidURL,
                        OSError,
                        ValueError,
                    ):
                        cleaned[0]["coverError"] = "invalid_cover"
                return cleaned
            if detail:
                skip_lyrics = query.get("_skipLyrics") is True
                query = {k: query[k] for k in _KEYS if k in query}
                if skip_lyrics:
                    query["_skipLyrics"] = True
            items = await (_qq(query) if src == "qq" else _worker(src, query))
            rows = []
            for item in items[:12]:
                row = _clean(src, item)
                if detail:
                    if (
                        row["id"] != query["id"]
                        or query.get("release")
                        and row.get("release") != query["release"]
                    ):
                        raise Failure(409, "selection_changed")
                    if not skip_cover and item.get("_image") and row.get("release"):
                        try:
                            row.update(
                                await _release_cover(
                                    src, row["release"], item["_image"]
                                ),
                                coverSource=src,
                            )
                        except Failure as exc:
                            row["coverError"] = exc.code
                        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
                            row["coverError"] = "invalid_cover"
                    row["loaded"] = True
                if row not in rows:
                    rows.append(row)
            return rows
    except Failure:
        raise
    except (TimeoutError, httpx.TimeoutException):
        raise Failure(504, "timeout") from None
    except (ImportError, OSError):
        raise Failure(502, "worker_failed") from None
    except Exception:  # noqa: BLE001 — 第三方异常可能含请求参数，仅返回错误分类
        raise Failure(502, "upstream_error") from None
