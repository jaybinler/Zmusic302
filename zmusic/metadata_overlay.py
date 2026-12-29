"""播放器接管边界。仅使用请求者的上游权限，失败保留原响应。"""

import asyncio
import logging
import sqlite3
import time
from collections import Counter, OrderedDict

from fastapi.responses import Response

from . import overlay_cover as covers
from . import overlay_lyrics as lyrics
from . import overlay_store as store
from .overlay_response import SONGS, Document, merge, song_fields
from .settings import Failure
from .storage import digest

LYRICS = {"getLyrics", "getLyricsBySongId"}
EXT = "getOpenSubsonicExtensions"
LOG = logging.getLogger("zmusic")


def stats(library, scope):
    """仅在事件循环中累计有界分区计数，不记录访问凭据或歌名。"""
    if not hasattr(library, "overlay_metrics"):
        library.overlay_metrics = OrderedDict()
    table = library.overlay_metrics
    if scope not in table:
        if len(table) >= 128:
            table.popitem(last=False)
        table[scope] = Counter()
    table.move_to_end(scope)
    return table[scope]


def _extension(doc):
    if doc.xml:
        return doc.original
    items = doc.root.setdefault("openSubsonicExtensions", [])
    if not any(e.get("name") == "songLyrics" for e in items):
        items.append({"name": "songLyrics", "versions": [1]})
        return doc.render()
    return doc.original


def _empty(params, name):
    if name == EXT or params.get("f") == "json":
        return Response(
            b'{"subsonic-response":{"status":"ok","version":"1.16.1","openSubsonic":true}}',
            media_type="application/json",
        )
    return Response(
        b'<subsonic-response xmlns="http://subsonic.org/restapi" status="ok" version="1.16.1" openSubsonic="true"/>',
        media_type="application/xml",
    )


async def authorized(client, cfg, params, sid):
    """用本次播放器凭据核对曲目访问权，独立于 115 文件定位。"""
    from .gateway import AUTH, _metadata

    q = {k: params[k] for k in AUTH if k in params}
    q.update(id=sid, f="json")
    response = await _metadata(client, cfg, "getSong.view", q)
    doc = Document(response)
    song = doc.root.get("song", {})
    if not doc.ok or str(song.get("id", "")) != sid:
        raise Failure(403, "song_denied")
    return song


def _same(t, song):
    return bool(song.get("path") and song.get("size") and t.matches(song))


async def _cover(client, cfg, params, read, counts, details):
    from .gateway import AUTH, _metadata

    key = params["id"]
    trace = details["trace"]
    t = await read(covers.resolve, key, True)
    if not t:
        raise Failure(404, "cover_inactive")
    details["song"] = digest(t.sid)[:12]
    raw = await authorized(client, cfg, params, t.sid)
    if not _same(t, raw):
        raise Failure(404, "cover_identity")
    if cfg.log_titles and raw.get("title"):
        details["title"] = str(raw["title"])[:256]
    reason = (
        "cover_stale"
        if not t.values.get("coverArt")
        or t.art_id(digest(cfg.server.upstream, params["u"])) != key
        else "cover_unavailable"
    )
    value = await read(covers.fetch, key)
    if value:
        try:
            result = await asyncio.to_thread(covers.image, value, params.get("size"))
            counts["covers"] += 1
            return result
        except (OSError, ValueError, SyntaxError, KeyError):
            counts["errors"] += 1
            reason = "cover_corrupt"
    trace["artFallback"] = reason
    if raw.get("coverArt") and not str(raw["coverArt"]).startswith(covers.PREFIX):
        q = {k: params[k] for k in (*AUTH, "size", "f") if k in params}
        q["id"] = raw["coverArt"]
        counts["fallbacks"] += 1
        return await _metadata(client, cfg, "getCoverArt.view", q, trace)
    raise Failure(404, reason)


async def _lyrics(client, cfg, params, read, counts, name, doc):
    legacy = name == "getLyrics"
    sid = "" if legacy else params.get("id")
    if not legacy and not sid:
        return None
    t = await read(lyrics.locate, sid, params.get("artist"), params.get("title"))
    if not t:
        return None
    raw = await authorized(client, cfg, params, t.sid)
    if not _same(t, raw):
        return None
    current = await read(lyrics.find, sid, params.get("artist"), params.get("title"))
    if not current or current[0].sid != t.sid or current[0].identity != t.identity:
        return None
    t, entry, opts = current
    if legacy:
        pair = (params.get("artist"), params.get("title"))
        final = {**raw, **store.effective(t, opts, raw)}
        if not any(pair == (s.get("artist"), s.get("title")) for s in (raw, final)):
            return None
    result = lyrics.apply(doc, legacy, t, entry, opts, raw)
    if result:
        counts["lyrics"] += 1
        if entry["synced"] and not legacy:
            counts["synced"] += 1
    return result


async def apply(client, cfg, library, name, params, response, details=None):
    """仅处理已授权响应或专用资源请求，数据库异常时不阻断常规元数据。"""
    from .gateway import _auth_mode

    virtual = name == "getCoverArt" and params.get("id", "").startswith(covers.PREFIX)
    if not virtual and name not in SONGS | LYRICS | {EXT}:
        return response
    if name == EXT and not params.get("u"):
        try:
            doc = Document(response or _empty(params, name))
            if not doc.ok and doc.absent():
                doc = Document(_empty(params, name))
            return _extension(doc) if doc.ok else response
        except (ValueError, TypeError, AttributeError):
            return response
    if (
        not library
        or not hasattr(library, "catalog")
        or library.restoring
        or len(params.multi_items()) != len(params)
        or not params.get("u")
        or _auth_mode(params) in {"missing", "invalid"}
    ):
        return response
    scope = digest(cfg.server.upstream, params["u"])
    counts = stats(library, scope)
    start = time.monotonic()
    counts["requests"] += 1

    async def read(fn, *args):
        return await asyncio.to_thread(
            store.read, library.catalog.path, scope, fn, *args
        )

    try:
        async with asyncio.timeout(
            min(4, cfg.server.timeout_seconds * 0.65)
            if not virtual
            else cfg.server.timeout_seconds
        ):
            if virtual:
                result = await _cover(
                    client, cfg, params, read, counts, details or {"trace": {}}
                )
            else:
                doc = Document(response or _empty(params, name))
                if not doc.ok:
                    if name not in LYRICS | {EXT} or not doc.absent():
                        return response
                    doc = Document(_empty(params, name))
                if name == EXT:
                    result = await read(
                        lambda db, s, o: _extension(doc) if o["lyrics"] else None
                    )
                elif name in LYRICS:
                    result = await _lyrics(client, cfg, params, read, counts, name, doc)
                else:
                    if name == "getSong" and str(
                        next((v.get("id") for k, v in doc.nodes() if k == "song"), "")
                    ) != params.get("id"):
                        return response
                    merged = await read(merge, doc)
                    if not merged:
                        return response
                    result, n = merged
                    counts["songs"] += n
            if library.restoring or library.rt.cfg is not cfg:
                return response
            if result is None:
                counts["fallbacks"] += 1
            return result or response
    except Failure:
        if virtual:
            raise
        counts["fallbacks"] += 1
        return response
    except Exception as exc:  # noqa: BLE001 - 仅隔离可选接管，禁止记录查询内容
        counts["errors"] += 1
        counts["fallbacks"] += 1
        LOG.warning("overlay route=%s reason=%s", name, type(exc).__name__)
        if virtual:
            if isinstance(exc, sqlite3.Error):
                raise Failure(503, "cover_database") from None
            if isinstance(exc, TimeoutError):
                raise Failure(504, "timeout") from None
            raise Failure(502, "cover_error") from None
        return response
    finally:
        counts["micros"] += round((time.monotonic() - start) * 1e6)


def lyric_rank(response):
    """只提取当前上游的歌词可用状态，鉴权错误不可回填。"""
    if response is None:
        return 0
    doc = Document(response)
    return lyrics.existing(doc, False) if doc.ok else (0 if doc.absent() else -1)


def compare(db, scope, song, rank=-1):
    """诊断只返回可显示的值及资源状态，不返回路径、图片或歌词正文。"""
    opts = store.flags(db, scope)
    t = store.tracks(db, scope, [str(song["id"])]).get(str(song["id"]))
    valid = bool(t and t.matches(song))
    final = (
        {**song, **song_fields(scope, opts, t, song)}
        if valid and opts["enabled"]
        else song
    )
    rows = []
    for k in store.KEYS:
        val = t.values.get(k) if valid else None
        old = song.get(k)
        now = final.get(k)
        if k == "coverArt":
            old = "上游引用" if old else ""
            val = "本地封面" if val else ""
            now = "本地封面" if str(now).startswith(covers.PREFIX) else old
        if k == "lyrics":
            old = {-1: "上游不可用", 0: "无歌词", 1: "普通歌词", 2: "同步歌词"}[rank]
            entry = lyrics.parse(store.resource(db, t, k)) if valid else None
            val = (
                ("本地同步歌词" if entry["synced"] else "本地普通歌词") if entry else ""
            )
            use = (
                entry
                and opts["enabled"]
                and opts[k]
                and _same(t, song)
                and rank >= 0
                and (t.priority.get(k, 1) >= 3 or rank < 1 + entry["synced"])
            )
            now = val if use else old
        rows.append([k, old or "", val or "", now or ""])
    return {"enabled": opts["enabled"], "matched": valid, "rows": rows}
