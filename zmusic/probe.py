"""仅在本地终端运行的单曲诊断，不提供 HTTP 管理入口。"""
import argparse
import asyncio
import getpass
import logging
from urllib.parse import parse_qsl

import httpx

from . import cloud
from .gateway import AUTH, lookup
from .settings import Failure, load


async def _run(args):
    cfg = load(args.config)
    params = dict(parse_qsl(getpass.getpass("Subsonic 认证查询串（无问号，不回显）: ")))
    params = {k: params[k] for k in AUTH if k in params}
    params["id"] = args.song
    budget = cfg.server.timeout_seconds * (8 if args.mode == "first" else 1)
    async with asyncio.timeout(budget), httpx.AsyncClient(
            timeout=cfg.server.timeout_seconds, trust_env=False, follow_redirects=False) as client:
        if args.mode == "first":
            for route in ("stream.view", "stream", "download.view", "download"):
                for ranged in (False, True):
                    headers = {"User-Agent": args.ua}
                    if ranged:
                        headers["Range"] = "bytes=0-1023"
                    url = f"http://127.0.0.1:{cfg.server.proxy_port}/rest/{route}"
                    async with client.stream("GET", url, params=params, headers=headers) as r:
                        print(route, "Range" if ranged else "GET", r.status_code,
                              "请求编号", r.headers.get("x-request-id", "-"))
                        if r.status_code != 302 or r.headers.get("content-length") != "0":
                            raise Failure(502, "first_hop_failed")
                        await cloud.validate(r.headers["location"], cfg.playback.cdn_hosts)
            return
        path, size = await lookup(client, cfg, params)
        print("极音乐鉴权和目录映射成功，字节数", size)
        if args.mode == "resolve":
            url = await cloud.resolve(cfg, path, size, args.ua)
            host = cloud.hostname(url)
            await cloud.validate(url, [host])
            print("候选主机（须独立核实归属）", host)


def main():
    """执行指定检查，屏蔽原始请求和异常详情。"""
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("lookup", "resolve", "first"))
    parser.add_argument("song")
    parser.add_argument("--ua", required=True)
    parser.add_argument("--config", default="/config/config.yaml")
    args = parser.parse_args()
    try:
        asyncio.run(_run(args))
    except Failure as exc:
        raise SystemExit(exc.code) from None
    except (httpx.TimeoutException, TimeoutError):
        raise SystemExit("timeout") from None
    except Exception:
        raise SystemExit("检查配置、网络及上游响应格式") from None


if __name__ == "__main__":
    main()
