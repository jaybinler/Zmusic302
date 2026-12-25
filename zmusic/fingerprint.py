"""限量读取已授权文件；fpcalc 只接收管道字节，不接触地址、密钥或磁盘文件。"""

import asyncio
import json
import re
import time

import httpx

from . import cloud, identifiers, tags
from .library import _identity, _params, _request, _scope, _sid
from .settings import Failure

FORMATS = {"mp3": "mp3", "flac": "flac", "m4a": "mov", "wav": "wav", "ogg": "ogg"}


async def calculate(stream, fmt, seconds):
    """固定解码器和最长分析时长。异常、取消或超时始终回收子进程。"""
    if fmt not in FORMATS:
        raise Failure(422, "unsupported_format")
    try:
        child = await asyncio.create_subprocess_exec(
            "fpcalc",
            "-format",
            FORMATS[fmt],
            "-length",
            str(seconds),
            "-json",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise Failure(503, "fpcalc_missing") from None
    try:
        stream.seek(0)
        while child.returncode is None:
            start = stream.tell()
            if start not in stream.blocks and (
                stream.meter[0] + tags.BLOCK >= stream.length
                or stream.meter[0] + tags.BLOCK > stream.limit
            ):
                break
            chunk = await asyncio.to_thread(stream.read, tags.BLOCK)
            if not chunk:
                break
            try:
                child.stdin.write(chunk)
                await child.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                break
        child.stdin.close()
        try:
            await child.stdin.wait_closed()
        except (BrokenPipeError, ConnectionResetError):
            pass
        out = await child.stdout.read(65536)
        code = await child.wait()
        if code not in (0, 3) or not out:
            raise Failure(
                422,
                "range_limit" if stream.meter[0] >= stream.limit else "invalid_audio",
            )
        value = json.loads(out)["fingerprint"]
        if not re.fullmatch("[A-Za-z0-9_-]{8,32768}", value):
            raise Failure(422, "invalid_audio")
        return value
    finally:
        if child.returncode is None:
            try:
                child.kill()
            except ProcessLookupError:
                pass
            await child.wait()


def account(runtime, scope):
    """读取已保存账号，禁止跨账号使用样本身份。"""
    origin = runtime.cfg.server.upstream
    user, password = runtime.vault.read(origin, runtime.vault.status(origin)["version"])
    if _scope(runtime.cfg, user) != scope:
        raise Failure(409, "scope_mismatch")
    return _params(user, password)


async def read(runtime, scope, sample, options, result, resolve_ids):
    """复核实时文件身份，标签与指纹共用一个分段缓存和硬预算。"""
    cfg = runtime.cfg
    metrics = result["metrics"]
    metrics["attempts"] = 1
    task = asyncio.current_task()
    meter = tags.Meter(lambda: task.cancelling() or cfg is not runtime.cfg)
    try:
        async with asyncio.timeout(75):
            async with httpx.AsyncClient(
                base_url=cfg.server.upstream, trust_env=False, timeout=10
            ) as client:
                song = (
                    await _request(
                        client, account(runtime, scope), "getSong", id=sample["sid"]
                    )
                )["song"]
            if (
                not sample["identity"]
                or _sid(song) != sample["sid"]
                or _identity(song) != sample["identity"]
                or type(song["size"]) != int
                or song["size"] <= 0
            ):
                raise Failure(409, "identity_changed")
            path = cfg.remote(song["path"])
            fmt = path[-1].rsplit(".", 1)[-1].lower()
            if fmt not in FORMATS:
                raise Failure(422, "unsupported_format")
            url = await cloud.resolve(cfg, path, song["size"], tags.UA)
            await cloud.validate(url, cfg.playback.cdn_hosts)
            with httpx.Client(trust_env=False, follow_redirects=False) as client:
                stream = tags.Ranges(
                    client, url, song["size"], meter, time.monotonic() + 60
                )
                stream.limit = options["mib"] * 1024**2
                raw = {}
                if fmt in ("mp3", "flac", "m4a"):
                    try:
                        raw = await asyncio.to_thread(tags.parse, stream, fmt)
                    except Failure as exc:
                        if exc.code not in (
                            "invalid_audio_tags",
                            "invalid_audio_container",
                        ):
                            raise
                ids = identifiers.extract(raw)
                if ids and ids not in result["ids"].values():
                    result["ids"]["分段标签"] = ids
                    if options["ids"] and await resolve_ids():
                        metrics["attempts"] = 0
                        return None
                duration = round(
                    float(
                        raw.get("duration")
                        or song.get("duration")
                        or sample["local"].get("duration")
                        or 0
                    )
                )
                if not 0 < duration <= 86400:
                    raise Failure(422, "missing_duration")
                fp = await calculate(stream, fmt, options["seconds"])
                metrics["generated"] = 1
                return dict(duration=duration, fingerprint=fp)
    finally:
        metrics["bytes"] = meter[0]
