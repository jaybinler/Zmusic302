"""115 文件操作仅按核验过的 ID 执行，超时后读回，禁止盲目重发。"""

import asyncio
import re
from pathlib import PurePosixPath

import httpx

from . import cloud, drive_check, write_guard
from .drive_check import BASE, require
from .settings import Failure, parts


async def _post(client, endpoint, data):
    try:
        url = (
            "https://webapi.115.com/rb/delete"
            if endpoint == "rb/delete"
            else BASE + "/" + endpoint
        )
        await cloud._json(client, "POST", url, data=data)
    except (httpx.HTTPError, Failure, ValueError):
        if write_guard.current() and write_guard.current().reason:
            raise
    await asyncio.sleep(0.7)


async def directory(client, path, create=False, *, cache=None):
    """逐级验证父子关系，建目录冲突后重新查询。"""
    parent = 0
    if cache is None:
        cache = {}
    for name in parts(str(path)):
        if parent not in cache:
            cache[parent] = await drive_check.listing(client, parent)
        row = drive_check.unique(cache[parent], name)
        if not row and create:
            await _post(client, "add", {"pid": parent, "cname": name})
            cache[parent] = await drive_check.listing(client, parent)
            row = drive_check.unique(cache[parent], name)
        require(row, "115 目录缺失或创建失败")
        parent = int(row["cid"])
    return parent


async def lookup(client, path, expected=None):
    """始终从根目录重新解析正式路径。"""
    return await drive_check._lookup(client, {}, str(path), expected)


async def transfer(client, src, dst, item, parent):
    """移动或改名，核验实际名称、源路径和目标身份。"""
    cache = {}
    require(
        await drive_check._lookup(client, cache, str(src)) == item
        and await drive_check._lookup(client, cache, str(dst)) is None,
        "115 切换前路径冲突",
    )
    require(
        await directory(client, dst.parent, cache=cache) == parent, "115 目标目录变化"
    )
    if src.parent == dst.parent:
        require(parent == item["parent"], "115 父目录变化")
        await _post(client, "batch_rename", {f"files_new_name[{item['id']}]": dst.name})
    else:
        require(
            src.name.casefold() == dst.name.casefold() and parent != item["parent"],
            "115 备份路径不匹配",
        )
        await _post(client, "move", {"pid": parent, "fid[0]": item["id"]})
    expected = {**item, "parent": parent}
    cache = {}
    require(
        await drive_check._lookup(client, cache, str(src)) is None
        and await drive_check._lookup(client, cache, str(dst)) == expected,
        "115 未按预期切换，检查自动编号或占用",
    )
    return expected


async def reverse(client, steps):
    """逆序核对本任务对象，自动编号时仅在原位为空且身份一致时回退。"""
    for src, dst, item, parent in reversed(steps):
        existing = await lookup(client, src)
        if existing == item:
            continue
        require(
            existing is None and await directory(client, dst.parent) == parent,
            "回退位置已变化",
        )
        rows = await drive_check.listing(client, parent)
        matches = [r for r in rows if str(r.get("fid")) == item["id"]]
        require(len(matches) == 1, "回退对象不明确")
        actual = dst.with_name(matches[0]["n"])
        require(
            actual.name.casefold() == dst.name.casefold()
            or re.fullmatch(
                re.escape(dst.stem) + r" ?\([0-9]+\)" + re.escape(dst.suffix),
                actual.name,
                re.IGNORECASE | re.ASCII,
            ),
            "对象被外部改名，停止回退",
        )
        expected = {**item, "parent": parent}
        require(await lookup(client, actual) == expected, "回退对象变化")
        if (
            actual.name.casefold() != src.name.casefold()
            and actual.parent != src.parent
        ):
            intermediate = src.with_name(actual.name)
            expected = await transfer(
                client, actual, intermediate, expected, item["parent"]
            )
            actual = intermediate
        await transfer(client, actual, src, expected, item["parent"])


async def discard(client, path, item):
    """仅清理已核验的任务临时旧版，保留永久首份。"""
    require(
        path.name.startswith("z302-old-")
        and PurePosixPath("/music_bak") not in path.parents
        and await lookup(client, path) == item,
        "临时旧版身份变化",
    )
    await _post(client, "rb/delete", {"pid": item["parent"], "fid[0]": item["id"]})
    require(await lookup(client, path) is None, "临时旧版待清理")
