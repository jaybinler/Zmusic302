"""单事件循环内管理播放请求和签发上限，配置变化不重建并发池。"""

import asyncio
import time
from collections import Counter, deque
from contextlib import asynccontextmanager

from .settings import Failure
from .sign_guard import SignGuard


class Capacity:
    """可调整上限的先进先出队列，等待取消时归还已分配的位置。"""

    def __init__(self):
        self.active = 0
        self.waiting = deque()
        self.limit = 0

    def _wake(self):
        while self.waiting and self.active < self.limit:
            future = self.waiting.popleft()
            if not future.done():
                self.active += 1
                future.set_result(None)

    @asynccontextmanager
    async def slot(self, limit, backlog, seconds, trace):
        """等待时间和队列容量分别受限，区分满队列和等待超时。"""
        self.limit = limit
        self._wake()
        trace.update(active=self.active, queued=len(self.waiting))
        if self.active >= limit and len(self.waiting) >= backlog:
            trace["busyReason"] = "full"
            raise Failure(503, "busy")
        future = asyncio.get_running_loop().create_future()
        self.waiting.append(future)
        trace["queued"] = max(0, len(self.waiting) - max(0, limit - self.active))
        self._wake()
        try:
            try:
                async with asyncio.timeout(seconds):
                    await future
            except TimeoutError:
                trace["busyReason"] = "timeout"
                raise Failure(503, "busy") from None
            trace["active"] = self.active
            yield
        finally:
            if future.cancelled():
                if future in self.waiting:
                    self.waiting.remove(future)
            else:
                self.active -= 1
            self._wake()


def _group(request):
    if len(request.scope["query_string"]) > 16384:
        return None
    params = request.query_params
    ua = request.headers.get("user-agent", "")
    if not ua or len(ua) > 1024 or len(params.multi_items()) != len(params):
        return None
    key = (params.get("u"), params.get("c"), params.get("id"), ua)
    return key if all(key) else None


class Admission:
    """重复 Range 仅共享排队资格，额外鉴权最多八个，取链仍独立限流。"""

    def __init__(self):
        self.media = Capacity()
        self.metadata = Capacity()
        self.signing = Capacity()
        self.sign_guard = SignGuard()
        self.groups = Counter()
        self.pending = {}
        self.extra = 0

    @asynccontextmanager
    async def enter(self, request, media, cfg, trace):
        """在鉴权前只做分流，不复用凭据、路径或授权结果。"""
        start = time.monotonic()
        stages = trace["stages"]
        key = (id(cfg), group) if media and (group := _group(request)) else None
        p = cfg.playback
        if key and (self.groups[key] or key in self.pending) and trace["ranged"]:
            trace["duplicateRange"] = True
            trace.update(active=self.media.active, queued=len(self.media.waiting))
            if self.extra >= min(8, 2 * p.concurrency):
                trace["busyReason"] = "duplicates"
                raise Failure(503, "busy")
            self.extra += 1
            try:
                if not self.groups[key]:
                    ready = await asyncio.shield(self.pending[key])
                    if not ready:
                        trace["busyReason"] = "timeout"
                        raise Failure(503, "busy")
                stages["queue"] = round((time.monotonic() - start) * 1000)
                yield
            finally:
                self.extra -= 1
                stages.setdefault("queue", round((time.monotonic() - start) * 1000))
            return
        slot = (
            self.media.slot(
                p.concurrency, p.queue_size, p.queue_timeout_ms / 1000, trace
            )
            if media
            else self.metadata.slot(16, 32, 1.5, trace)
        )
        ticket = None
        if key and key not in self.pending and not self.groups[key]:
            ticket = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            async with slot:
                stages["queue"] = round((time.monotonic() - start) * 1000)
                if key:
                    self.groups[key] += 1
                if ticket:
                    self.pending.pop(key).set_result(True)
                try:
                    yield
                finally:
                    if key:
                        self.groups[key] -= 1
                        if not self.groups[key]:
                            del self.groups[key]
        finally:
            if ticket and not ticket.done():
                self.pending.pop(key).set_result(False)
            stages.setdefault("queue", round((time.monotonic() - start) * 1000))

    async def resolve(self, cfg, trace, factory, ua):
        """仅取链任务所有者占一个位置，包含取消和配置切换期间的任务。"""
        p = cfg.playback
        start = time.monotonic()
        state = {}
        try:
            async with self.signing.slot(
                p.concurrency, 16, p.queue_timeout_ms / 1000, state
            ):
                if state["queued"]:
                    trace["stages"]["signQueue"] = round(
                        (time.monotonic() - start) * 1000
                    )
                with self.sign_guard.playback(cfg, ua):
                    return await factory()
        finally:
            if "busyReason" in state:
                trace["busyReason"] = "signing"
                trace["stages"]["signQueue"] = round((time.monotonic() - start) * 1000)
