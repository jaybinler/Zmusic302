"""管理员主动发起的连接检查、曲目搜索与单曲诊断。"""

import asyncio
import hashlib
import json
import secrets
import time

import httpx

from . import cloud
from .gateway import _metadata, lookup
from .settings import Failure
from .trace import measure


def _params(user, password):
    salt = secrets.token_hex(12)
    token = hashlib.md5((password + salt).encode(), usedforsecurity=False).hexdigest()
    return dict(u=user, t=token, s=salt, v="1.16.1", c="ZMusic302", f="json")


async def diagnose(runtime, data):
    """只向已配置服务发请求，不返回签名、令牌或密码。"""
    cfg = runtime.cfg
    steps = []
    last = time.monotonic()

    def mark(step):
        nonlocal last
        now = time.monotonic()
        steps.append(dict(step=step, ms=round((now - last) * 1000)))
        last = now

    async with httpx.AsyncClient(
        timeout=cfg.server.timeout_seconds, trust_env=False
    ) as client:
        if data.action in ("tgtodrive", "drive"):
            cookie, _ = await cloud._authorize(client, cfg.tgtodrive)
            mark("TgtoDrive 授权")
            if data.action == "drive":
                page = await cloud._json(
                    client,
                    "GET",
                    "https://webapi.115.com/files",
                    params={"cid": 0, "cur": 1, "limit": 1},
                    headers={"Cookie": cookie},
                )
                if not page.get("state"):
                    raise Failure(
                        503,
                        "session_expired"
                        if str(page.get("errno", page.get("errNo"))) == "990001"
                        else "list_failed",
                    )
                mark("115 根目录读取")
            return dict(steps=steps)
        if data.action == "directory":
            roots = {m.remote_115_dir for m in cfg.mappings if m.enabled}
            if data.query not in roots:
                raise Failure(403, "unmapped")
            cookie, _ = await cloud._authorize(client, cfg.tgtodrive)
            async with httpx.AsyncClient(
                headers={"Cookie": cookie}, trust_env=False
            ) as drive:
                parent = 0
                for part in data.query[1:].split("/"):
                    parent = int((await cloud._find(drive, parent, part, False))["cid"])
                    if parent <= 0:
                        raise Failure(409, "invalid_directory")
            mark("115 目录存在")
            return dict(steps=steps)
        if data.action == "music":
            response = await _metadata(
                client, cfg, "ping.view", {"f": "json", "v": "1.16.1", "c": "ZMusic302"}
            )
            result = json.loads(response.body)["subsonic-response"]
            if result.get("status") != "ok" and str(
                result.get("error", {}).get("code")
            ) not in ("10", "40", "41"):
                raise Failure(502, "metadata_status")
            mark("极音乐接口可达")
            return dict(steps=steps)
        if not data.user or not data.password or not data.query:
            raise Failure(400, "missing_auth")
        query = _params(data.user, data.password)
        if data.action == "overlay":
            from . import metadata_overlay
            from .library import _scope

            song = await metadata_overlay.authorized(client, cfg, query, data.query)
            try:
                original = await _metadata(
                    client,
                    cfg,
                    "getLyricsBySongId.view",
                    {**query, "id": data.query},
                    allow_absent=True,
                )
                rank = metadata_overlay.lyric_rank(original)
            except (Failure, ValueError, TypeError, AttributeError, httpx.HTTPError):
                rank = -1
            return await runtime.library.db(
                metadata_overlay.compare, _scope(cfg, data.user), song, rank
            )
        if data.action == "search":
            query.update(query=data.query, songCount=20, artistCount=0, albumCount=0)
            response = await _metadata(client, cfg, "search3.view", query)
            result = json.loads(response.body)["subsonic-response"]
            if result.get("status") != "ok":
                raise Failure(401, "song_denied")
            return dict(
                songs=[
                    {k: s.get(k, "") for k in ("id", "title", "artist", "size")}
                    for s in result.get("searchResult3", {}).get("song", [])[:20]
                ]
            )
        details = {"diagnostic": True}
        path, size = await lookup(client, cfg, dict(query, id=data.query), details)
        mark("极音乐鉴权与路径映射")
    url = await cloud.resolve(
        cfg,
        path,
        size,
        data.ua,
        store=runtime.store,
        details=details,
        locks=runtime.locks,
    )
    mark("115 授权、文件核验与直链签发")
    host = cloud.discover(url, cfg, runtime.store, "诊断")
    await cloud.validate(url, [host])
    mark("HTTPS 及公网地址校验")
    return dict(
        steps=steps,
        host=host,
        approved=cloud.approved(host, cfg.playback.cdn_hosts),
        size=size,
        title=details.get("title"),
        path="/" + "/".join(path),
        hit=details.get("hit"),
    )


async def benchmark(runtime, data):
    """串行执行两次完整诊断，分别认证，不写入播放事件。"""
    cfg = runtime.cfg
    samples = []
    for _ in range(2):
        stages = {}
        start = time.monotonic()
        async with asyncio.timeout(cfg.server.timeout_seconds):
            result = await measure(stages, diagnose(runtime, data))
        if cfg is not runtime.cfg:
            raise Failure(409, "config_changed")
        samples.append(
            {
                "hit": result["hit"],
                "stages": stages,
                "ms": round((time.monotonic() - start) * 1000),
            }
        )
    return {**result, "samples": samples}
