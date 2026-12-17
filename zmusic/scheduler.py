"""单实例、可取消的服务检测。"""

import asyncio
import time
from types import SimpleNamespace

import httpx

from .diagnostics import diagnose
from .settings import Failure

SERVICES = ("music", "tgtodrive", "drive")


async def check(runtime, action):
    """同一服务只允许一项检测在途，结果仅写回对应配置。"""
    if action not in SERVICES or action in runtime.checking:
        raise Failure(503, "busy")
    cfg = runtime.cfg
    runtime.checking.add(action)
    store = runtime.store
    store.revision += 1
    start = time.monotonic()
    code = None
    try:
        async with asyncio.timeout(cfg.server.timeout_seconds):
            result = await diagnose(runtime, SimpleNamespace(action=action))
        code = "ok"
        return result
    except Failure as exc:
        code = exc.code
        raise
    except (TimeoutError, httpx.TimeoutException):
        code = "timeout"
        raise Failure(504, code) from None
    except httpx.RequestError:
        code = "network_error"
        raise Failure(502, code) from None
    except Exception:  # noqa: BLE001 - 上游异常不能携带认证内容进入日志
        code = "upstream_error"
        raise Failure(502, code) from None
    finally:
        runtime.checking.discard(action)
        if code and runtime.cfg is cfg:
            if code == "ok":
                store.playback_alerts.pop(action,None)
            store.checks[action] = {
                "ts": int(time.time()),
                "code": code,
                "ms": round((time.monotonic() - start) * 1000),
            }
        store.revision += 1


async def schedule(runtime):
    """启动或配置变更后按新间隔等待；停止管理服务时由生命周期取消。"""
    while True:
        runtime.changed.clear()
        cfg = runtime.cfg
        if not cfg.check_enabled:
            await runtime.changed.wait()
            continue
        try:
            await asyncio.wait_for(runtime.changed.wait(), cfg.check_minutes * 60)
        except TimeoutError:
            if cfg is runtime.cfg:
                await asyncio.gather(
                    *(check(runtime, s) for s in SERVICES), return_exceptions=True
                )
