"""管理端单曲补全。候选保留在有界服务端缓存，浏览器不能任意提交字段值或请求地址。"""

import asyncio
import json
import re
import secrets
import time
from contextvars import ContextVar
from typing import Literal

from pydantic import Field

from . import song_keys, fill_stats, domestic, health, matching, providers, rescore
from . import enrichment as store
from .settings import Failure, Model

requests_made = ContextVar("requests_made", default=None)


class Request(Model):
    """只允许已登录的控制台操作指定分区的单首歌曲。"""

    action: Literal[
        "overview",
        "configure",
        "test",
        "detail",
        "search",
        "cover",
        "resources",
        "save",
        "reject",
        "undo",
        "edit",
        "lock",
        "unlock",
        "review",
    ]
    scope: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")
    sid: str = Field(default="", max_length=256)
    version: str = Field(default="", max_length=64)
    source: Literal["mb", "caa", "lrc", "tencent", "netease", "qq", "kugou"] = "mb"
    enabled: bool = False
    timeout: int = Field(default=10, ge=2, le=30)
    query: str = Field(default="", max_length=256)
    token: str = Field(default="", max_length=64)
    index: int = Field(default=0, ge=0, le=128)
    fields: list[str] = Field(default_factory=list, max_length=8)
    auto: bool = False
    batch: int = Field(default=0, ge=0, le=2147483647)
    value: str = Field(default="", max_length=32000)


class Online:
    """跨管理会话共享来源限速，预览按分区、曲目及版本绑定。"""

    def __init__(self, library):
        self.library = library
        self.db = library.db
        self.cache = {}
        library.invalidate_online = self.invalidate
        self.locks = {s: asyncio.Lock() for s in providers.SOURCES}
        self.active = {}
        self.last = {}
        self.generation = 0
        self.cooldown = {}

    def invalidate_review(self, cmd):
        """复核状态变化后，只撤销该库、该批次、该歌曲的旧选择。"""
        for token, (_, key, _) in list(self.cache.items()):
            if key[:2] == (cmd.scope, cmd.sid) and key[3] == cmd.batch:
                del self.cache[token]

    def invalidate(self):
        """恢复数据库后作废所有预览并中断旧库的在途查询。"""
        self.generation += 1
        self.cooldown.clear()
        self.cache.clear()
        for task in self.active.values():
            task.cancel()

    def _cache_key(self, cmd, src, query):
        # 请求参数与平台实际读取的字段一致，避免复制资源正文。
        payload = query
        if src in domestic.SOURCES and isinstance(query, dict) and "id" in query:
            payload = {
                k: query[k]
                for k in (*domestic._KEYS, "_skipCover", "_skipLyrics")
                if k in query
            }
        return json.dumps([self.generation, cmd.scope, src, payload], sort_keys=True)

    async def _read(self, cmd, src, query):
        async with self.locks[src]:
            state = fill_stats.context.get()
            key = None
            if state is not None:
                key = self._cache_key(cmd, src, query)
                cached = state[0].get(key)
                if (
                    cached is None
                    and isinstance(query, dict)
                    and "albumLookup" in query
                    and not query.get("art")
                ):
                    # 已获取整专曲序、封面的发行资料可覆盖相同发行的简版查询。
                    for art in (True, False):
                        full = dict(albumLookup=query["albumLookup"], positions=True)
                        if art:
                            full["art"] = True
                        cached = state[0].get(self._cache_key(cmd, src, full))
                        if cached is not None:
                            break
                if cached is not None:
                    prefs = await self.db(store.preferences, Request(action="overview"))
                    if not prefs.get(src, (False,))[0]:
                        raise Failure(409, "source_disabled")
                    fill_stats.count(src, "hits")
                    return cached
            if src not in self.cooldown:
                self.cooldown[src] = (
                    0,
                    time.monotonic() + await self.db(health.read, src),
                )
            if self.cooldown.get(src, (0, 0))[1] > time.monotonic():
                fill_stats.count(src, "cooling")
                raise Failure(429, "source_cooling")
            delay = self.last.get(src, 0) + 1.05 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            prefs = await self.db(store.preferences, Request(action="overview"))
            enabled, timeout = prefs.get(src, (False, 10))
            if not enabled:
                raise Failure(409, "source_disabled")
            self.last[src] = time.monotonic()
            meter = requests_made.get()
            if meter is not None:
                meter.append(src)
            fill_stats.count(src, "misses")
            task = asyncio.create_task(providers.fetch(src, query, timeout))
            self.active[src] = task
            try:
                result = await task
                if key is not None and not any(
                    row.get("coverError") or row.get("lyricError") for row in result
                ):
                    state[0].put(key, result)
                self.cooldown[src] = (0, 0)
                return result
            except Failure as exc:
                fill_stats.count(src, "failed")
                if exc.code in (
                    "source_rate",
                    "source_unavailable",
                    "source_restricted",
                    "timeout",
                    "upstream_error",
                    "worker_failed",
                ):
                    count = min(6, self.cooldown.get(src, (0, 0))[0] + 1)
                    seconds = (
                        min(300, 10 * 2 ** (count - 1))
                        if count >= 3
                        or exc.code
                        in ("source_rate", "source_restricted", "source_unavailable")
                        else 0
                    )
                    seconds = max(seconds, getattr(exc, "retry_after", 0))
                    self.cooldown[src] = (count, time.monotonic() + seconds)
                    if seconds:
                        await self.db(health.record, src, seconds, exc.code)
                raise
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                fill_stats.count(src, "failed")
                raise Failure(502, "upstream_error") from exc
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise Failure(409, "source_disabled") from None
            finally:
                self.active.pop(src, None)

    async def resources(self, cmd, local, row, *, cover=True, lyrics=True):
        """仅使用服务端选定的曲目证据读取详情，保留统一的开关和限流校验。"""
        query = dict(row)
        if not cover:
            query["_skipCover"] = True
        if not lyrics:
            query["_skipLyrics"] = True
        items = await self._read(cmd, row["source"], query)
        if not items:
            raise Failure(404, "not_found")
        return matching.assess(local, items[0])

    async def _album_data(self, cmd, local, rows, prefs, targets, albums, errors):
        """同一批次只复用同平台同发行的专辑资料，曲序与歌词永不共享。"""
        if albums is None:
            return
        fetched = False
        for row in rows:
            if (
                not row.get("release")
                or not row["points"]["专辑"]
                or not rescore.aligned(local, row)
            ):
                continue
            key = (row["source"], row["release"], row["album"])
            cache = albums.get(key, {})
            positions = any(
                k in targets and not row.get(k) for k in ("discNumber", "track")
            )
            if (
                (positions and cache.get("positions"))
                or (
                    "albumArtist" in targets
                    and not row.get("albumArtist")
                    and cache.get("checked")
                )
                or (
                    "coverArt" in targets
                    and not row.get("coverArt")
                    and cache.get("coverArt")
                )
            ):
                fill_stats.count(
                    cache.get("coverSource", row["source"])
                    if "coverArt" in targets and cache.get("coverArt")
                    else row["source"],
                    "hits",
                )
            if (
                row["source"] in ("netease", "qq")
                and (
                    (
                        not cache.get("checked")
                        and "albumArtist" in targets
                        and not row.get("albumArtist")
                    )
                    or (positions and not cache.get("positions"))
                )
                and row["source"] not in errors
            ):
                try:
                    info = await self._read(
                        cmd,
                        row["source"],
                        {
                            "albumLookup": row["release"],
                            "positions": positions,
                        },
                    )
                    cache["checked"] = True
                    cache["positions"] = positions or row["source"] == "netease"
                    if (
                        info
                        and info[0].get("id") == row["release"]
                        and info[0].get("title") == row["album"]
                    ):
                        for k in ("albumArtist", "year"):
                            if info[0].get(k):
                                cache[k] = info[0][k]
                        cache["songs"] = {t["id"]: t for t in info[1:101]}
                except Failure as exc:
                    errors[row["source"]] = exc.code
            song = cache.get("songs", {}).get(row["id"], {})
            if song.get("title") == row["title"]:
                for k in ("track", "discNumber"):
                    if song.get(k):
                        row.setdefault(k, song[k])
            for k in (
                "albumArtist",
                "year",
                "coverArt",
                "image",
                "coverSource",
                "coverArea",
                "coverPixels",
            ):
                if k in cache and k not in row:
                    row[k] = cache[k]
                    if k in ("albumArtist", "year"):
                        row.setdefault("cacheDerived", []).append(k)
            if (
                "coverArt" in targets
                and not row.get("coverArt")
                and not fetched
                and "caa" not in errors
                and row["source"] == "mb"
                and prefs.get("caa", (False,))[0]
                and row["points"]["时长"]
                and len(
                    {
                        r.get("release")
                        for r in rows
                        if r["source"] == "mb" and rescore.aligned(local, r)
                    }
                )
                == 1
            ):
                fetched = True
                try:
                    result = await self._read(cmd, "caa", row["release"])
                    if result:
                        row.update(result[0], coverSource="caa")
                except Failure as exc:
                    errors["caa"] = exc.code
            if key not in albums and len(albums) >= 12:
                albums.pop(next(iter(albums)))
            cache.update(
                {
                    k: row[k]
                    for k in (
                        "albumArtist",
                        "year",
                        "coverArt",
                        "image",
                        "coverSource",
                        "coverArea",
                        "coverPixels",
                    )
                    if row.get(k)
                    and k not in row["blocked"]
                    and not (
                        k
                        in (
                            "coverArt",
                            "image",
                            "coverSource",
                            "coverArea",
                            "coverPixels",
                        )
                        and row.get("coverError")
                    )
                }
            )
            albums[key] = cache

    async def candidates(
        self,
        cmd,
        snapshot,
        prefs,
        *,
        batch=False,
        skip_cover=False,
        targets=(),
        mode="strict",
        albums=None,
    ):
        """共享来源限速及版本判断，仅返回候选和允许补缺的字段。"""
        local = snapshot["local"]
        original, artist = local.get("title", ""), local.get("artist", "")
        from .album_match import title as clean_title

        title = clean_title(rescore.title(original), artist)
        query = cmd.query.strip()
        if not query or query == " ".join(filter(None, [original, artist])):
            query = " ".join(filter(None, [title, artist]))
        if (
            not query.strip()
            or len(query) > 256
            or re.search(
                r"(?i)[\\:/?=&\x00-\x1f]|password|cookie|token|authorization",
                query.replace(" & ", " ").replace(" / ", " "),
            )
        ):
            raise Failure(400, "invalid_keyword")
        sources = [
            s for s in providers.SOURCES if s != "caa" and prefs.get(s, (False,))[0]
        ]
        if not sources:
            raise Failure(409, "source_disabled")
        # 仅默认检索使用结构化字段，手动修改的关键词按自由搜索处理。
        mb_query = (
            (title, artist)
            if title and artist and query == title + " " + artist and '"' not in query
            else query
        )
        generation = self.generation

        async def candidates(src, gaps):
            keyword = mb_query if src == "mb" else query
            try:
                items = await self._read(cmd, src, keyword)
            except Failure as exc:
                if (
                    src == "mb"
                    or not targets
                    or mode == "strict"
                    or len(sources) < 2
                    or exc.code not in ("timeout", "upstream_error")
                ):
                    raise
                items = await self._read(cmd, src, keyword)
            ranked = (
                rescore.rank(local, items)
                if batch
                else [matching.assess(local, r) for r in items]
            )
            if (
                batch
                and cmd.auto
                and mode != "strict"
                and src in domestic.SOURCES
                and not cmd.query.strip()
                and set(gaps) & rescore.RESOURCE
                and not any(r["points"]["曲名"] and r["points"]["歌手"] for r in ranked)
                and (alternate := song_keys.alternative(title, artist))
                and alternate != query
            ):
                try:
                    more = await self._read(cmd, src, alternate)
                    ranked = rescore.rank(local, [*items, *more])
                except Failure as exc:
                    if exc.code == "source_disabled":
                        raise
                    return ranked, exc.code
            ranked.sort(key=lambda r: r["score"], reverse=True)
            error = None
            if src in domestic.SOURCES and ranked:
                for item in ranked:
                    item["loaded"] = False
                    item["eligible"] = False
                limit = 3 if targets and mode != "strict" else 1
                for idx, row in enumerate(ranked[:limit]):
                    if (
                        not cmd.auto
                        or not row["points"]["曲名"]
                        or not row["points"]["歌手"]
                    ):
                        continue
                    if limit > 1 and (
                        not row["points"]["版本"]
                        or (
                            any(c.endswith("不一致") for c in row["conflicts"])
                            and not ("lyrics" in gaps and rescore.recording_match(row))
                        )
                    ):
                        continue
                    try:
                        ranked[idx] = await self.resources(
                            cmd,
                            local,
                            row,
                            cover=not skip_cover and (not batch or "coverArt" in gaps),
                            lyrics=not batch or "lyrics" in gaps,
                        )
                    except Failure as exc:
                        error = exc.code
                        if error == "not_found":
                            continue
                        break
                    if limit > 1 and set(gaps) <= set(
                        rescore.decide(local, rescore.rank(local, ranked), gaps, mode)[
                            0
                        ]
                    ):
                        break
            return ranked, error

        rows, errors = [], {}
        groups = [sources]
        if targets and mode != "strict" and cmd.auto:
            primary = (
                {"lrc"}
                if set(targets) == {"lyrics"} and not re.search(r"[一-鿿]", query)
                else domestic.SOURCES
            )
            from .diagnosis import CAPABILITIES

            usable = [
                s
                for s in sources
                if set(targets) & CAPABILITIES[s]
                or s == "mb"
                and "coverArt" in targets
                and prefs.get("caa", (False,))[0]
            ]
            if not usable:
                return [], {}, []
            # 智能批次最后才查询 MusicBrainz。仅有西文歌词需求时优先 LRCLIB。
            groups = [
                [s for s in usable if s in primary],
                [s for s in usable if s not in primary and s != "mb"],
            ]
            if "mb" in usable:
                groups.append(["mb"])
        for group in groups:
            gaps = set(targets)
            if rows and targets and mode != "strict" and cmd.auto:
                accepted, problems = rescore.decide(
                    local, rescore.rank(local, rows), targets, mode
                )
                gaps = set(targets) - accepted.keys()
                if problems.get("lyrics") == "纯音乐":
                    gaps.discard("lyrics")
                group = [
                    s
                    for s in group
                    if gaps & CAPABILITIES[s]
                    or s == "mb"
                    and "coverArt" in gaps
                    and prefs.get("caa", (False,))[0]
                ]
            if (
                batch
                and prefs.get("caa", (False,))[0]
                and "mb" in group
                and gaps == {"coverArt"}
                and self.cooldown.get("caa", (0, 0))[1] > time.monotonic()
            ):
                group = [s for s in group if s != "mb"]
                errors["caa"] = "source_cooling"
                fill_stats.count("caa", "cooling")
            if (
                batch
                and "mb" in group
                and self.cooldown.get("mb", (0, 0))[1] > time.monotonic()
            ):
                state = fill_stats.context.get()
                key = self._cache_key(cmd, "mb", mb_query)
                if state is None or key not in state[0]:
                    group = [s for s in group if s != "mb"]
                    errors["mb"] = "source_cooling"
                    fill_stats.count("mb", "cooling")
            if not group:
                continue
            results = await asyncio.gather(
                *(candidates(s, gaps) for s in group), return_exceptions=True
            )
            if generation != self.generation:
                raise Failure(409, "selection_changed")
            for src, items in zip(group, results):
                if isinstance(items, Exception):
                    errors[src] = (
                        items.code if isinstance(items, Failure) else "upstream_error"
                    )
                else:
                    ranked, problem = items
                    rows.extend(ranked)
                    if problem:
                        errors[src] = problem
            if targets and mode != "strict" and cmd.auto:
                accepted, problems = rescore.decide(
                    local, rescore.rank(local, rows), targets, mode
                )
                gaps = set(targets) - accepted.keys()
                if problems.get("lyrics") == "纯音乐":
                    gaps.discard("lyrics")
                if not gaps:
                    break
                await self._album_data(cmd, local, rows, prefs, gaps, albums, errors)
                if generation != self.generation:
                    raise Failure(409, "selection_changed")
                if set(targets) <= set(
                    rescore.decide(local, rescore.rank(local, rows), targets, mode)[0]
                ):
                    break
        rows.sort(key=lambda r: (r["score"], bool(r.get("synced"))), reverse=True)
        if batch:
            return rows, errors, []
        # 同名歌手的未核实版本可能与首选同分，不能凭搜索顺序自动决定。
        ambiguous = any(
            r.get("loaded") is False
            and r["points"]["曲名"]
            and r["points"]["歌手"]
            and not any(x.endswith("不一致") for x in r["conflicts"])
            for r in rows
        )
        chosen = matching.automatic(local, rows) if cmd.auto and not ambiguous else []
        return rows, errors, chosen

    async def _match(self, cmd, snapshot, prefs):
        from . import cover_share, field_policy

        missing = snapshot["local"]["missing"]
        cover = None
        if cmd.auto and "coverArt" in missing:
            cover = await self.db(cover_share.local_candidate, cmd.scope, snapshot)
        if cover and (
            set(missing) == {"coverArt"}
            or not any(v[0] for k, v in prefs.items() if k != "caa")
        ):
            rows, errors, chosen = [], {}, []
        else:
            rows, errors, chosen = await self.candidates(
                cmd, snapshot, prefs, skip_cover=bool(cover)
            )
        if chosen:
            levels = await self.db(field_policy.current, cmd.scope)
            chosen = [
                k
                for k in chosen
                if levels.get(k) != "忽略" and not (cover and k == "coverArt")
            ]
        if cover:
            snapshot = await self.db(
                cover_share.adopt,
                cmd,
                snapshot,
                cover,
                chosen,
                rows[0] if chosen else {},
            )
            chosen.append("coverArt")
        elif chosen:
            snapshot = await self.db(
                store.commit, cmd.model_copy(update={"fields": chosen}), rows[0], "自动"
            )
        if not chosen:
            latest = await self.db(store.snapshot, cmd.scope, cmd.sid)
            if latest["version"] != cmd.version:
                raise Failure(409, "selection_changed")
        return self._preview(cmd, snapshot, rows, errors, chosen)

    def _preview(self, cmd, snapshot, rows, errors, chosen):
        key = secrets.token_hex(24)
        if len(self.cache) >= 12:
            self.cache.pop(next(iter(self.cache)))
        # 每组预览最多缓存一份图片，其余可按需重新获取。
        for r in rows[1:]:
            for k in ("image", "coverArt", "coverSource"):
                r.pop(k, None)
        self.cache[key] = (
            time.monotonic() + 600,
            (cmd.scope, cmd.sid, snapshot["version"], cmd.batch),
            rows,
        )
        return {
            "state": snapshot,
            "rows": rows,
            "token": key,
            "errors": errors,
            "adopted": chosen,
        }

    async def execute(self, cmd):
        """分派受限管理命令，网络等待期间不占用 SQLite 锁。"""
        for key, (expiry, _, _) in list(self.cache.items()):
            if expiry < time.monotonic():
                del self.cache[key]
        if cmd.action == "configure":
            if (
                cmd.source == "tencent"
                and cmd.enabled
                and not providers.KEY_FILE.is_file()
            ):
                raise Failure(403, "source_credentials")
            self.generation += 1
            self.cache.clear()
            self.cooldown.pop(cmd.source, None)
        prefs = await self.db(store.preferences, cmd)
        if cmd.action == "configure" and not cmd.enabled:
            # 停用时中断正在执行的详情链，等待原生子进程结束。排队请求在锁内再检查开关。
            active = self.active.get(cmd.source)
            if active is not None:
                active.cancel()
                await asyncio.gather(active, return_exceptions=True)
        if cmd.action in ("overview", "configure"):
            stats = await self.db(store.summary, cmd.scope) if cmd.scope else {}
            return {
                "stats": stats,
                "sources": [
                    {
                        "id": k,
                        "name": v[0],
                        "description": v[1],
                        "enabled": prefs.get(k, (False, 10))[0],
                        "timeout": prefs.get(k, (False, 10))[1],
                    }
                    for k, v in providers.SOURCES.items()
                ],
            }
        if cmd.action == "test":
            q = (
                "ffd6ebf5-10c1-3cca-915e-04c0aba926f3"
                if cmd.source == "caa"
                else "Imagine John Lennon"
            )
            if cmd.source in domestic.SOURCES:
                q = "遇见 孙燕姿"
            rows = await self._read(cmd, cmd.source, q)
            return {"count": len(rows)}
        if not cmd.sid or not cmd.scope or self.library.restoring:
            raise Failure(409, "selection_changed")
        state = await self.db(store.snapshot, cmd.scope, cmd.sid)
        if cmd.action == "detail":
            return state
        if state["version"] != cmd.version:
            raise Failure(409, "selection_changed")
        if cmd.action == "search":
            if cmd.batch and cmd.auto:
                raise Failure(400, "invalid_input")
            return await self._match(cmd, state, prefs)
        if cmd.action == "review":
            from .batch_store import review_rows

            rows = await self.db(review_rows, cmd)
            return self._preview(cmd, state, rows, {}, [])
        if cmd.action in ("lock", "unlock", "edit"):
            from .batch_store import manual

            return await self.db(manual, cmd)
        if cmd.action == "undo":
            return await self.db(store.commit, cmd, {}, "撤销")
        cached = self.cache.get(cmd.token)
        if (
            not cached
            or cached[1] != (cmd.scope, cmd.sid, cmd.version, cmd.batch)
            or cmd.index >= len(cached[2])
        ):
            raise Failure(409, "selection_changed")
        row = cached[2][cmd.index]
        if cmd.action == "resources":
            if row["source"] not in domestic.SOURCES:
                raise Failure(400, "invalid_input")
            updated = await self.resources(cmd, state["local"], row)
            latest = await self.db(store.snapshot, cmd.scope, cmd.sid)
            if (
                latest["version"] != cmd.version
                or self.cache.get(cmd.token) is not cached
                or cached[0] < time.monotonic()
            ):
                raise Failure(409, "selection_changed")
            # 刷新后轮换令牌，避免并发预览导致提交未展示的图片或歌词。
            rows = [
                {
                    k: v
                    for k, v in item.items()
                    if k not in ("image", "coverArt", "coverSource")
                }
                for item in cached[2]
            ]
            rows[cmd.index] = updated
            key = secrets.token_hex(24)
            del self.cache[cmd.token]
            self.cache[key] = (cached[0], cached[1], rows)
            return {"token": key, "rows": rows}
        if cmd.action == "save" and row.get("loaded") is False:
            raise Failure(409, "preview_required")
        if cmd.action == "cover":
            if row["source"] != "mb" or not row.get("release"):
                raise Failure(400, "invalid_input")
            result = await self._read(cmd, "caa", row["release"])
            if not result:
                raise Failure(404, "not_found")
            if self.cache.get(cmd.token) is not cached or cached[0] < time.monotonic():
                raise Failure(409, "selection_changed")
            for item in cached[2]:
                item.pop("coverArt", None)
                item.pop("image", None)
                item.pop("coverSource", None)
            row.update(result[0], coverSource="caa")
            return row
        result = await self.db(
            store.commit, cmd, row.copy(), "确认" if cmd.action == "save" else "拒绝"
        )
        self.cache.pop(cmd.token, None)
        return result
