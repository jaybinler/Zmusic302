"""受限本地目录和 115 同目录伴随资源，只读且限制体积。"""

import asyncio
import io
import os
import re
import time
from pathlib import Path

import httpx
from PIL import Image

from . import cloud, tags
from .settings import Failure


def image_ok(data):
    """在像素上限内实际解码图片，不信任扩展名。"""
    try:
        with Image.open(io.BytesIO(data), formats=["PNG", "GIF", "JPEG", "WEBP"]) as im:
            if im.width * im.height > 16000000:
                return False
            im.load()
            return True
    except (OSError, ValueError, Image.DecompressionBombError, SyntaxError):
        return False


def lyric_type(text):
    """识别时间戳及非空纯文本。"""
    if not text.strip():
        return "无资源"
    return (
        "同步歌词"
        if re.search(r"\[\d{1,3}:[0-5]\d(?:[.:]\d{1,3})?\]", text)
        else "纯文本"
    )


def decode(data):
    """支持带 BOM 的 Unicode 及常见中文歌词。"""
    for enc in (
        ["utf-16"]
        if data.startswith((b"\xff\xfe", b"\xfe\xff"))
        else ["utf-8-sig", "gb18030", "big5"]
    ):
        try:
            text = data.decode(enc)
            if "\0" not in text:
                return text
        except UnicodeError:
            continue
    raise Failure(422, "bad_encoding")


def _names(name):
    stem = name.rsplit(".", 1)[0]
    return {
        stem + ".lrc": 524288,
        **{
            n + "." + e: 2097152
            for n in (stem, "cover", "folder", "front")
            for e in ("jpg", "png", "jpeg", "webp")
        },
    }


def _local(path):
    root = Path(os.environ.get("ZMUSIC_READONLY_ROOT", ""))
    if not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise Failure(403, "local_disabled")
    target = root.resolve()
    for name in path:
        if (
            not name
            or name in (".", "..")
            or any(x in name for x in ("/", "\\", ":", "\0"))
        ):
            raise Failure(403, "invalid_path")
        target = target / name
        if target.is_symlink():
            raise Failure(403, "invalid_path")
    if not target.resolve().is_relative_to(root.resolve()):
        raise Failure(403, "invalid_path")
    return target


def local_tags(path, size, ext, meter, inspect_id3=False):
    """只读挂载按 115 映射的相对路径定位，复用区间预算。"""
    file = _local(path)
    if not file.is_file() or file.stat().st_size != size:
        raise Failure(409, "file_mismatch")
    with file.open("rb") as stream:
        return tags.parse(
            tags.Ranges(None, stream, size, meter, time.monotonic() + 30),
            ext,
            inspect_id3,
        )


async def _remote(cfg, path, names, meter, store, record):
    opts = {"trust_env": False, "timeout": cfg.server.timeout_seconds}
    async with httpx.AsyncClient(**opts) as auth:
        cookie, uid = await cloud._authorize(auth, cfg.tgtodrive)
        auth.cookies.clear()
        async with httpx.AsyncClient(
            headers={"Cookie": cookie, "User-Agent": tags.UA}, **opts
        ) as drive:
            parent = 0
            for name in path[:-1]:
                parent = int((await cloud._find(drive, parent, name, False))["cid"])
                if parent <= 0:
                    raise Failure(409, "invalid_directory")
            rows = await cloud._find(drive, parent, set(names), True)
            for row in rows:
                name = row["n"].casefold()
                limit = names[name]
                size = int(row["s"])
                if not 0 < size <= min(limit, 8388608 - meter[1]):
                    yield name, None
                    continue
                url = await cloud._sign(drive, row, size, uid)
                cloud.discover(url, cfg, store, "伴随", record)
                await cloud.validate(url, cfg.playback.cdn_hosts)
                async with auth.stream(
                    "GET",
                    url,
                    headers={"User-Agent": tags.UA, "Accept-Encoding": "identity"},
                ) as r:
                    if (
                        r.status_code != 200
                        or r.headers.get("content-encoding", "identity") != "identity"
                    ):
                        raise Failure(422, "read_failed")
                    buf = bytearray()
                    async for chunk in r.aiter_raw(16384):
                        meter[1] += len(chunk)
                        if len(buf) + len(chunk) > size:
                            raise Failure(422, "range_limit")
                        buf.extend(chunk)
                    yield name, bytes(buf) if len(buf) == size else None


async def _files(cfg, path, names, meter, local, store, record):
    if not local:
        async for pair in _remote(cfg, path, names, meter, store, record):
            yield pair
        return

    def find():
        folder = _local(path[:-1])
        return [f.name for f in folder.iterdir() if f.name.casefold() in names]

    for f in await asyncio.to_thread(find):
        name = f.casefold()

        def read(filename, limit):
            file = _local((*path[:-1], filename))
            if not file.is_file() or file.stat().st_size > limit:
                return None
            with file.open("rb") as stream:
                return stream.read(limit + 1)

        data = await asyncio.to_thread(read, f, min(names[name], 8388608 - meter[1]))
        meter[1] += len(data or b"")
        yield name, data if data and len(data) <= names[name] else None


async def inspect_files(cfg, path, meter, local, part="both", store=None, record=None):
    """仅匹配同名 LRC 及常用封面文件。保留多图状态与独立歌词。"""
    names = {k.casefold(): v for k, v in _names(path[-1]).items()}
    result = {"LRC": "无资源", "伴随封面": "无资源"}
    if part != "both":
        names = {
            k: v for k, v in names.items() if k.endswith(".lrc") == (part == "lrc")
        }
        result.pop("LRC" if part == "cover" else "伴随封面")
    values = {}
    covers = []
    async with asyncio.timeout(45):
        async for name, data in _files(cfg, path, names, meter, local, store, record):
            if name.endswith(".lrc"):
                if data is None:
                    result["LRC"] = "读取失败"
                else:
                    try:
                        text = decode(data)
                        result["LRC"] = lyric_type(text)
                        values["lyrics"] = text[:32000]
                    except Failure:
                        result["LRC"] = "编码异常"
            else:
                covers.append(
                    "可用"
                    if data and await asyncio.to_thread(image_ok, data)
                    else "无效或超限"
                )

    if part != "both":
        result.pop("LRC" if part == "cover" else "伴随封面", None)
    if covers:
        result["伴随封面"] = "可用" if "可用" in covers else "无效或超限"
        result["伴随图片明细"] = "、".join(covers)
        if "可用" in covers:
            values["coverArt"] = "有"
    return result, values
