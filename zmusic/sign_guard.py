"""面向播放的 115 签发退避。每个网关独立，按配置和客户端 UA 隔离。"""

import asyncio
import math
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

from .settings import Failure
from .storage import digest

_current = ContextVar("playback_signing", default=None)


def _delay(header):
    if not header:
        return 0
    if header.isascii() and header.isdecimal() and len(header) <= 10:
        return int(header)
    try:
        return max(
            0, math.ceil(parsedate_to_datetime(header).timestamp() - time.time())
        )
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


class Refused(Failure):
    """仅保留可公开的状态和等待秒数，不带回上游正文或签名。"""

    def __init__(self, headers):
        super().__init__(503, "sign_rejected")
        self.retry_after = _delay(headers.get("retry-after"))
        self.transient = "retry-after" not in headers and "allow" not in headers


class Cooling(Failure):
    """本地退避响应，不伪造上游 HTTP 状态。"""

    def __init__(self, seconds):
        super().__init__(503, "sign_cooling")
        self.retry_after = max(1, math.ceil(seconds))


@dataclass
class _Window:
    until: float
    delay: int
    probing: bool = False


class SignGuard:
    """在同一事件循环内限制恢复探测；只保存匿名键和短期计时。"""

    def __init__(self):
        self.windows = OrderedDict()

    def _ready(self, key):
        w = self.windows.get(key)
        if w:
            remaining = w.until - time.monotonic()
            if w.probing or remaining > 0:
                raise Cooling(remaining)
            if remaining < -60:
                self.windows.pop(key)
                return None
        return w

    @contextmanager
    def playback(self, cfg, ua):
        """在极音乐鉴权后、云端授权前拦截仍需等待的请求。"""
        key = (id(cfg), digest(ua))
        self._ready(key)
        token = _current.set((self, key))
        try:
            yield
        finally:
            _current.reset(token)

    async def attempt(self, key, send, first):
        """一次拒绝后至多再发一次签发请求；等待期满只放行一个探测。"""
        window = self._ready(key)
        if window:
            window.probing = True
        try:
            try:
                result = await send(first)
            except Refused as err:
                current = self.windows.get(key)
                if current is not window:
                    # 另一在途请求已建立等待窗口，不重复申请；尊重更长的服务端等待。
                    if current:
                        current.until = max(
                            current.until, time.monotonic() + err.retry_after
                        )
                        err.retry_after = max(
                            1, math.ceil(current.until - time.monotonic())
                        )
                    raise
                delay = min(30, window.delay * 2) if window else 2
                window = _Window(
                    time.monotonic() + max(delay, err.retry_after), delay, True
                )
                self.windows[key] = window
                self.windows.move_to_end(key)
                if len(self.windows) > 128:
                    self.windows.popitem(last=False)
                err.retry_after = max(delay, err.retry_after)
                if not first or not err.transient or delay != 2:
                    raise
                scheduled = window.until
                await asyncio.sleep(delay)
                if self.windows.get(key) is not window or window.until > scheduled:
                    raise Cooling(window.until - time.monotonic()) from None
                try:
                    result = await send(False)
                except Refused as again:
                    window.delay = 4
                    again.retry_after = max(window.delay, again.retry_after)
                    window.until = time.monotonic() + again.retry_after
                    raise
            if window and self.windows.get(key) is window:
                del self.windows[key]
            return result
        finally:
            if window:
                window.probing = False


async def sign_request(send, first):
    """只在播放上下文内启用恢复控制，诊断和写入继续使用单次签发语义。"""
    active = _current.get()
    if not active:
        return await send(first)
    guard, key = active
    return await guard.attempt(key, send, first)
