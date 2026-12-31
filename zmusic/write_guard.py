"""批次独立的上游退避。仅传递公开的接口名、状态码和时间。"""

import asyncio
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from .settings import Failure
from .sign_guard import _delay

_current = ContextVar("write_guard", default=None)
_NAMES = {
    "/files": "115 目录查询",
    "/files/move": "115 移动",
    "/files/add": "115 创建目录",
    "/files/batch_rename": "115 改名",
    "/rb/delete": "115 清理",
    "/api/115/openapi-cookie": "TgtoDrive 授权",
    "/app/chrome/downurl": "115 签发",
    "/3.0/sampleinitupload.php": "115 上传初始化",
}


@dataclass
class Guard:
    """一次单曲或探测共享的退避信号，即使内层转换异常也保留原因。"""

    phase: str = "双端预检"
    reason: str = ""
    delay: int = 0
    preview: bool = False
    directories: dict | None = None
    album: dict | None = None
    requests: int = 0
    last_request: float = 0

    def stop(self, name, status, after=0):
        """记录首次失败，阻止本轮继续请求。"""
        if not self.reason:
            self.reason = f"{self.phase} · {name} · {status}"
            self.delay = after
        raise Failure(503, self.reason)


@contextmanager
def batch(**kwargs):
    """隔离播放与单曲管理，跨 asyncio.run 保留本次批次信号。"""
    guard = Guard(**kwargs)
    token = _current.set(guard)
    try:
        yield guard
    finally:
        _current.reset(token)


def current():
    """返回当前批次，非批次请求保持原行为。"""
    return _current.get()


class Temporary(Exception):
    """只在读取目录时允许有限重试。"""


def check(response, name, retry=False):
    """写请求不自动重放，尊重 Retry-After。"""
    guard = current()
    if not guard:
        return
    status = response.status_code
    after = _delay(response.headers.get("retry-after"))
    if status in (405, 429) or 500 <= status < 600:
        if retry and status >= 500 and not after:
            raise Temporary
        guard.stop(name, f"HTTP {status}", after)
    if status >= 300 and status not in (401, 403):
        raise Failure(502, f"{guard.phase} · {name} · HTTP {status}")


async def request(send, method, url):
    """只有目录 GET 可重试一次，传输失败或服务持续不可用时暂停。"""
    guard = current()
    path = urlsplit(url).path
    name = _NAMES.get(path, "115 请求")
    if guard.reason:
        raise Failure(503, guard.reason)
    read = method == "GET" and path == "/files"
    for first in (True, False):
        try:
            if guard.album is not None:
                delay = guard.last_request + 0.35 - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                guard.last_request = time.monotonic()
            guard.requests += 1
            return await send(first)
        except Temporary:
            pass
        except httpx.TransportError:
            if not (read and first):
                guard.stop(name, "网络异常")
        await asyncio.sleep(1)


def response_status(response, method, url, first):
    """在通用错误映射前获取真实 HTTP 状态。"""
    path = urlsplit(url).path
    check(
        response,
        _NAMES.get(path, "115 请求"),
        first and method == "GET" and path == "/files",
    )


def postpone(db, job, guard, *, automatic=True):
    """与条目更新同事务保存恢复时间，连续失败逐步延长冷却。"""
    row = db.execute("SELECT attempts FROM write_wait WHERE job=?", (job,)).fetchone()
    attempts = (row[0] if row else 0) + 1
    delay = guard.delay or 600 * 2 ** min(3, attempts - 1)
    db.execute("UPDATE jobs SET state='paused' WHERE id=? AND state='running'", (job,))
    db.execute(
        "INSERT OR REPLACE INTO write_wait VALUES(?,?,?,?,?)",
        (job, time.time() + delay, guard.reason, attempts, int(automatic)),
    )
