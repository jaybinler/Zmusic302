"""容器启动入口，不启用原始访问日志。"""

import asyncio
import logging
import os
import signal
import socket
from contextlib import nullcontext
from pathlib import Path
import sys

import uvicorn
from pydantic import ValidationError

from .gateway import create_app
from .settings import load
from .admin import admin_app
from .runtime import Runtime


class Listener(uvicorn.Server):
    """两个端口由同一个进程统一接收退出信号。"""

    def capture_signals(self):
        """信号交给外层生命周期管理。"""
        return nullcontext()


async def _run(cfg, path):
    folder = Path(
        os.environ.get(
            "ZMUSIC_DATA",
            "/data" if str(path) == "/config/config.yaml" else path.parent / "data",
        )
    )
    runtime = None
    apps = []
    admin_socket = None
    try:
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        candidate = Runtime(path, folder)
        admin = admin_app(candidate)
        runtime = candidate
        admin_socket = socket.socket()
        admin_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        admin_socket.bind(("0.0.0.0", cfg.server.admin_port))
        admin_socket.listen()
        admin_socket.setblocking(False)
        apps.append((admin, cfg.server.admin_port, [admin_socket]))
        logging.getLogger("zmusic").info("management port=%d", cfg.server.admin_port)
    except Exception:
        if admin_socket:
            admin_socket.close()
        logging.error(
            "management_disabled: check admin port, /data permissions and database version"
        )
    apps.append((create_app(cfg, runtime=runtime), cfg.server.proxy_port, None))
    servers = [
        Listener(
            uvicorn.Config(
                app,
                host="0.0.0.0",
                port=port,
                access_log=False,
                proxy_headers=False,
                log_level="error",
                ws="none",
                timeout_graceful_shutdown=5,
            )
        )
        for app, port, _ in apps
    ]

    def stop(*args):
        for server in servers:
            server.should_exit = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    try:
        await asyncio.gather(
            *(server.serve(sockets=item[2]) for server, item in zip(servers, apps))
        )
    finally:
        if runtime:
            runtime.store.db.close()


def main():
    """校验配置后监听指定端口，仅记录脱敏请求结果。"""
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(message)s")
    logging.getLogger("zmusic").setLevel(logging.INFO)
    logging.getLogger("httpx").disabled = True
    try:
        path = Path(sys.argv[1] if len(sys.argv) > 1 else "/config/config.yaml")
        cfg = load(path)
    except ValidationError as exc:
        for error in exc.errors(include_input=False):
            print(error["loc"], error["msg"], file=sys.stderr)
        raise SystemExit(2) from None
    except Exception:
        raise SystemExit("无法读取配置文件，请检查路径、权限和 YAML 格式") from None
    asyncio.run(_run(cfg, path))


if __name__ == "__main__":
    main()
