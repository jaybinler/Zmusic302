"""管理端单曲补全。候选保留在有界服务端缓存，浏览器不能任意提交字段值或请求地址。"""

import asyncio
import re
import secrets
import time
from typing import Literal

from pydantic import Field

from . import enrichment as store
from . import matching, providers
from .settings import Failure, Model


class Request(Model):
    """只允许已登录的控制台操作指定分区的单首歌曲。"""

    action: Literal[
        "overview",
        "configure",
        "test",
        "detail",
        "search",
        "cover",
        "save",
        "reject",
        "undo",
    ]
    scope: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")
    sid: str = Field(default="", max_length=256)
    version: str = Field(default="", max_length=64)
    source: Literal["mb", "caa", "lrc", "tencent"] = "mb"
    enabled: bool = False
    timeout: int = Field(default=10, ge=2, le=30)
    query: str = Field(default="", max_length=256)
    token: str = Field(default="", max_length=64)
    index: int = Field(default=0, ge=0, le=100)
    fields: list[str] = Field(default_factory=list, max_length=8)
    auto: bool = False


class Online:
    """跨管理会话共享来源限速，预览按分区、曲目及版本绑定。"""

    def __init__(self, library):
        self.library = library
        self.db = library.db
        self.cache = {}
        self.locks = {s: asyncio.Lock() for s in providers.SOURCES}
        self.last = {}
        self.generation = 0

    async def _read(self, cmd, src, query):
        async with self.locks[src]:
            delay = self.last.get(src, 0) + 1.05 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            prefs = await self.db(store.preferences, Request(action="overview"))
            enabled, timeout = prefs.get(src, (False, 10))
            if not enabled:
                raise Failure(409, "source_disabled")
            self.last[src] = time.monotonic()
            return await providers.fetch(src, query, timeout)

    async def _match(self, cmd, snapshot, prefs):
        local = snapshot["local"]
        query = cmd.query.strip() or " ".join(
            filter(None, [local.get("title"), local.get("artist")])
        )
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
        title, artist = local.get("title", ""), local.get("artist", "")
        mb_query = (
            (title, artist)
            if title and artist and query == title + " " + artist and '"' not in query
            else query
        )
        generation = self.generation
        results = await asyncio.gather(
            *(self._read(cmd, s, mb_query if s == "mb" else query) for s in sources),
            return_exceptions=True,
        )
        if generation != self.generation:
            raise Failure(409, "selection_changed")
        rows, errors = [], {}
        for src, items in zip(sources, results):
            if isinstance(items, Exception):
                errors[src] = (
                    items.code if isinstance(items, Failure) else "upstream_error"
                )
            else:
                rows.extend(matching.assess(local, r) for r in items)
        rows.sort(key=lambda r: (r["score"], bool(r.get("synced"))), reverse=True)
        chosen = matching.automatic(local, rows) if cmd.auto and not errors else []
        if chosen:
            snapshot = await self.db(
                store.commit, cmd.model_copy(update={"fields": chosen}), rows[0], "自动"
            )
        if not chosen:
            latest = await self.db(store.snapshot, cmd.scope, cmd.sid)
            if latest["version"] != cmd.version:
                raise Failure(409, "selection_changed")
        key = secrets.token_hex(24)
        if len(self.cache) >= 12:
            self.cache.pop(next(iter(self.cache)))
        self.cache[key] = (
            time.monotonic() + 600,
            (cmd.scope, cmd.sid, snapshot["version"]),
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
        prefs = await self.db(store.preferences, cmd)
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
            return await self._match(cmd, state, prefs)
        if cmd.action == "undo":
            return await self.db(store.commit, cmd, {}, "撤销")
        cached = self.cache.get(cmd.token)
        if (
            not cached
            or cached[1] != (cmd.scope, cmd.sid, cmd.version)
            or cmd.index >= len(cached[2])
        ):
            raise Failure(409, "selection_changed")
        row = cached[2][cmd.index]
        if cmd.action == "cover":
            if row["source"] != "mb" or not row.get("release"):
                raise Failure(400, "invalid_input")
            result = await self._read(cmd, "caa", row["release"])
            if not result:
                raise Failure(404, "not_found")
            if cmd.token not in self.cache:
                raise Failure(409, "selection_changed")
            for item in cached[2]:
                item.pop("coverArt", None)
                item.pop("image", None)
            row.update(result[0], coverSource="caa")
            return row
        result = await self.db(
            store.commit, cmd, row, "确认" if cmd.action == "save" else "拒绝"
        )
        self.cache.pop(cmd.token, None)
        return result
