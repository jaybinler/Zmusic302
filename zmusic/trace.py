"""仅收集固定字段，绝不保存完整请求。"""

import re
import time
from contextvars import ContextVar
from functools import wraps

from .storage import digest

_current = ContextVar("gateway_timings", default=None)


def route_label(route):
    """只保留短接口标识，阻止任意路径或令牌进入日志。"""
    if re.fullmatch(r"[A-Za-z][a-zA-Z0-9]{0,39}(?:\.view)?", route) and not re.search(
        r"(?i)token|password|secret|cookie|apikey|[0-9a-f]{16}|\d{9}", route
    ):
        return route
    return "unknown"


def describe(request, name, media):
    """提取请求类别与匿名曲目标识，丢弃原始 UA 和查询参数。"""
    ua = request.headers.get("user-agent", "").lower()
    client = next(
        (
            v
            for v in (
                "android",
                "okhttp",
                "dart",
                "iphone",
                "ipad",
                "windows",
                "macintosh",
                "linux",
            )
            if v in ua
        ),
        "other",
    )
    stamp = time.time_ns() // 1_000_000
    trace = dict(
        start=stamp,
        method=request.method,
        client=client,
        ranged="range" in request.headers,
        stages={},
    )
    details = {"trace": trace}
    if (
        request.method in ("GET", "HEAD")
        and len(request.scope["query_string"]) <= 16384
        and (media or name in ("scrobble", "getSong"))
    ):
        params = request.query_params
        ids = params.getlist("id")
        if len(ids) == 1 and ids[0]:
            details["song"] = digest(ids[0])[:12]
        if name == "scrobble":
            trace["report"] = {"true": "submit", "false": "playing"}.get(
                params.get("submission", "").lower(), "unspecified"
            )
    return details


def timed(stage):
    """按异步请求累加阶段时长，含失败和重试。"""

    def decorate(fn):
        @wraps(fn)
        async def run(*args, **kwargs):
            stages = _current.get()
            if stages is None:
                return await fn(*args, **kwargs)
            start = time.monotonic()
            try:
                return await fn(*args, **kwargs)
            finally:
                stages[stage] = stages.get(stage, 0) + round(
                    (time.monotonic() - start) * 1000
                )

        return run

    return decorate


async def measure(stages, job):
    """将计时上下文约束在当前请求内。"""
    token = _current.set(stages)
    try:
        return await job
    finally:
        _current.reset(token)
