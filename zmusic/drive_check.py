"""115 严格只读路径检查。任何分页、授权或身份错误都不能推断为缺失。"""

import re
from pathlib import PurePosixPath

import httpx

from . import cloud, write_guard
from .settings import Failure, parts
from .storage import digest

BASE = "https://webapi.115.com/files"


def require(ok, message):
    """阻断不确定状态，只返回可公开的原因。"""
    if not ok:
        raise Failure(409, message)


async def listing(client, parent):
    """核对父目录、分页总数与独立 ID 后才交付完整列表。"""
    seen = set()
    rows = []
    total = None
    for _ in range(40):
        page = await cloud._json(
            client,
            "GET",
            BASE,
            params={
                "cid": parent,
                "offset": len(rows),
                "limit": 500,
                "show_dir": 1,
                "cur": 1,
                "o": "file_name",
                "asc": 1,
                "record_open_time": 0,
            },
        )
        require(page.get("state") is True, "115 授权或列表异常")
        cid = page["cid"] if "cid" in page else page["path"][-1]["cid"]
        count = int(page["count"])
        batch = page["data"]
        require(
            int(cid) == parent
            and int(page["offset"]) == len(rows)
            and total in (None, count)
            and isinstance(batch, list),
            "115 目录或分页变化",
        )
        total = count
        for item in batch:
            file = "fid" in item
            key = (file, int(item["fid" if file else "cid"]))
            require(
                key[1] > 0
                and key not in seen
                and int(item["cid" if file else "pid"]) == parent
                and isinstance(item["n"], str)
                and item["n"],
                "115 目录条目异常",
            )
            seen.add(key)
            rows.append(item)
        if len(rows) == total:
            return rows
        if not batch or len(rows) > total:
            break
    raise Failure(409, "115 列表不完整")


def unique(rows, name, file=False, expected=None):
    """忽略英文大小写。多个候选仅允许凭已登记的文件 ID 唯一定位。"""
    hits = [r for r in rows if r["n"].casefold() == name.casefold()]
    if not hits:
        return None
    label = "文件" if file else "目录"
    require(all(("fid" in r) == file for r in hits), f"115 文件与目录类型冲突 · {name}")
    if len(hits) > 1 and file and expected and expected.get("id"):
        hits = [r for r in hits if str(r["fid"]) == str(expected["id"])]
    require(len(hits) == 1, f"115 {label}重名或登记身份不唯一 · {name}")
    return hits[0]


async def _lookup(client, cache, path, expected=None):
    parent = 0
    segments = parts(path)
    guard = write_guard.current()
    hints = guard.directories if guard and guard.preview else None
    for pos, name in enumerate(segments):
        prefix = tuple(segments[: pos + 1])
        if hints is not None and pos < len(segments) - 1 and prefix in hints:
            cache["hint", parent, name] = hints[prefix]
            parent = hints[prefix]
            continue
        if parent not in cache:
            cache[parent] = await listing(client, parent)
        last = pos == len(segments) - 1
        row = unique(cache[parent], name, last, expected if last else None)
        if not row:
            return None
        if last:
            sha = str(row.get("sha", "")).lower()
            require(
                re.fullmatch("[a-f0-9]{40}", sha)
                and row.get("pc")
                and int(row["s"]) >= 0,
                "115 原件证据不足",
            )
            cache["spelling", str(path)] = row["n"]
            return {
                "id": str(row["fid"]),
                "pc": row["pc"],
                "sha": sha,
                "size": int(row["s"]),
                "parent": parent,
            }
        parent = int(row["cid"])
        if hints is not None and len(hints) < 4096:
            hints[prefix] = parent


def check_lyrics(cache, path):
    """拒绝为共享同名歌词的多个云端音频自动切换 LRC。"""
    parent = 0
    for segment in parts(str(path.parent)):
        if ("hint", parent, segment) in cache:
            parent = cache["hint", parent, segment]
            continue
        row = unique(cache[parent], segment)
        if not row:
            return
        parent = int(row["cid"])
    for row in cache[parent]:
        if "fid" not in row or row["n"].casefold() == path.name.casefold():
            continue
        other = PurePosixPath(row["n"])
        if other.suffix.lower() in {
            ".mp3",
            ".flac",
            ".m4a",
            ".ogg",
            ".opus",
            ".aac",
            ".wav",
            ".ape",
            ".wma",
            ".alac",
            ".dsf",
            ".dff",
        }:
            require(
                other.stem.casefold() != path.stem.casefold(),
                "115 多个音频共用同名歌词，请复核",
            )


async def inspect(
    cfg, remote, relative, backups=None, original=None, lyrics=False, known=None
):
    """读取音频、歌词和对应备份，账号仅保留摘要。"""
    guard = write_guard.current()
    group = guard.album if guard else None
    cache = (
        {}
        if group is None
        else group.setdefault("reads", {}).setdefault(guard.phase, {})
    )
    if group is not None and "auth" in group:
        cookie, uid = group["auth"]
    else:
        async with httpx.AsyncClient(timeout=12, trust_env=False) as auth:
            cookie, uid = await cloud._authorize(auth, cfg.tgtodrive)
        if group is not None:
            group["auth"] = cookie, uid
    async with httpx.AsyncClient(
        headers={"Cookie": cookie}, timeout=12, trust_env=False
    ) as client:
        result = {"account": digest(uid), "root": remote}
        for key, path in (("audio", relative), ("lrc", relative.with_suffix(".lrc"))):
            result[key] = await _lookup(
                client, cache, remote + "/" + path.as_posix(), (known or {}).get(key)
            )
            saved = original or relative
            if key == "lrc":
                saved = saved.with_suffix(".lrc")
            require(
                await _lookup(
                    client,
                    cache,
                    "/music_bak/" + saved.as_posix(),
                    (backups or {}).get(key),
                )
                == (backups or {}).get(key),
                "115 备份路径已占用或登记对象变化，需人工复核",
            )
        if lyrics:
            check_lyrics(cache, PurePosixPath(remote, relative.as_posix()))
        return result
