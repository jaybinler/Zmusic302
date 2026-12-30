"""限定在 115 根目录下的固定静音样本。无任意路径写入、删除或上传入口。"""

import asyncio
import hashlib
import secrets
import time
from typing import Literal

import httpx
from pydantic import Field

from . import cloud
from .settings import Failure, Model

FOLDER = "ZMusic302-WriteTest"
FILE = "ZMusic302-Test.mp3"
ALT_FOLDER = "ZMusic302-目录验证"
ALT_FILE = "ZMusic302-文件验证.mp3"
# 120 帧无主数据的 MPEG-1 Layer III 静音，约 3.13 秒。
SAMPLE = (b"\xff\xfb\x90\x00" + bytes(413)) * 120
SHA = hashlib.sha1(SAMPLE, usedforsecurity=False).hexdigest()
BASE = "https://webapi.115.com/files"
ERRORS = (
    Failure,
    httpx.HTTPError,
    TimeoutError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    OverflowError,
)


class Command(Model):
    """客户端只能选择预检或指定类型的往返改名。"""

    action: Literal["check", "file", "folder"]
    ticket: str = Field(default="", max_length=64)


def _require(condition, message):
    if not condition:
        raise Failure(409, message)


async def _list(client, parent):
    rows = []
    offset = 0
    total = None
    for _ in range(40 if parent == 0 else 1):
        page = await cloud._json(
            client,
            "GET",
            BASE,
            params={
                "cid": parent,
                "offset": offset,
                "limit": 500,
                "show_dir": 1,
                "cur": 1,
                "o": "file_name",
                "asc": 1,
                "record_open_time": 0,
            },
        )
        _require(page.get("state") is True, "115 目录读取失败，请检查授权或限流")
        cid = page["cid"] if "cid" in page else page["path"][-1]["cid"]
        count = int(page["count"])
        batch = page["data"]
        _require(
            int(cid) == parent
            and int(page["offset"]) == offset
            and isinstance(batch, list)
            and total in (None, count),
            "目录分页或身份变化",
        )
        if parent:
            _require(count == 1, "测试目录只能包含一个指定样本")
        total = count
        offset += len(batch)
        rows.extend(
            r
            for r in batch
            if parent or r["n"].casefold() in (FOLDER.casefold(), ALT_FOLDER.casefold())
        )
        if offset == total:
            return rows
        if not batch or offset > total:
            break
    raise Failure(409, "目录列表不完整，停止验证")


async def _snapshot(client):
    roots = await _list(client, 0)
    _require(len(roots) == 1, "请检查根目录下的专用测试目录和临时名称冲突")
    root = roots[0]
    _require(
        "fid" not in root
        and int(root["pid"]) == 0
        and root["n"] in (FOLDER, ALT_FOLDER),
        "测试目录类型或位置异常",
    )
    cid = int(root["cid"])
    _require(cid > 0, "目录 ID 无效")
    (row,) = await _list(client, cid)
    _require(
        "fid" in row and int(row["cid"]) == cid and row["n"] in (FILE, ALT_FILE),
        "请仅放入指定名称的静音 MP3",
    )
    fid = int(row["fid"])
    _require(
        fid > 0
        and fid != cid
        and int(row["s"]) == len(SAMPLE)
        and str(row.get("sha", "")).lower() == SHA,
        "样本 ID、大小或 SHA-1 不符，请使用原始静音样本",
    )
    return (cid, fid), (root["n"], row["n"])


async def _attempt(client, identity, index, name):
    # 即使写请求超时也只查询结果，禁止盲目重发。
    status = "接口已响应"
    try:
        reply = await cloud._json(
            client,
            "POST",
            BASE + "/batch_rename",
            data={f"files_new_name[{identity[index]}]": name},
        )
        if reply.get("state") is not True:
            code = str(reply.get("errno", reply.get("errNo", "")))
            status = "115 未确认改名" + (
                f"（错误码 {code}）" if code.isdecimal() and len(code) <= 10 else ""
            )
    except ERRORS:
        status = "请求异常或超时"
    for delay in (0.5, 1.5):
        await asyncio.sleep(delay)
        try:
            seen, names = await _snapshot(client)
        except ERRORS:
            continue
        if seen != identity:
            return None, "对象 ID 变化"
        if names[index] == name:
            return names, status
    return None, status


async def _roundtrip(client, identity, action):
    index = 0 if action == "folder" else 1
    original = (FOLDER, FILE)
    changed = (ALT_FOLDER, FILE) if index == 0 else (FOLDER, ALT_FILE)
    result = {"action": action, "renamed": False, "restored": False}
    seen, status = await _attempt(client, identity, index, changed[index])
    if seen != changed:
        return {
            **result,
            "message": status
            + "，未确认临时名称及样本身份。请在 115 核对两个名称，必要时手动复原。",
        }
    result["renamed"] = True
    seen, status = await _attempt(client, identity, index, original[index])
    if seen != original:
        return {
            **result,
            "message": status + "，恢复未确认。请在 115 手动核对并恢复原名。",
        }
    return {
        **result,
        "restored": True,
        "message": "改名及恢复均经云端回读，目录 ID、文件 ID、大小和 SHA-1 一致。",
    }


class Trial:
    """串行执行独立试验，预检凭据绑定管理会话、115 账号和样本身份。"""

    def __init__(self):
        self.pending = None
        self.lock = asyncio.Lock()

    async def execute(self, cfg, command, session):
        """仅在管理员选择验证后操作，凭据五分钟内限用一次。"""
        if self.lock.locked():
            raise Failure(409, "115 试验进行中")
        async with self.lock:
            session_key = hashlib.sha256(session.encode()).digest()
            for mapping in cfg.mappings:
                _require(
                    mapping.remote_115_dir.lstrip("/").partition("/")[0].casefold()
                    not in (FOLDER.casefold(), ALT_FOLDER.casefold()),
                    "测试目录与音乐库映射冲突",
                )
            pending = self.pending
            if command.action != "check":
                _require(
                    pending
                    and pending[0] == command.ticket
                    and pending[1] == session_key
                    and time.monotonic() < pending[2],
                    "请重新只读预检",
                )
            self.pending = None
            options = {
                "trust_env": False,
                "timeout": min(12, cfg.server.timeout_seconds),
            }
            try:
                async with asyncio.timeout(45):
                    async with httpx.AsyncClient(**options) as auth:
                        cookie, uid = await cloud._authorize(auth, cfg.tgtodrive)
                    async with httpx.AsyncClient(
                        headers={"Cookie": cookie}, **options
                    ) as client:
                        identity, names = await _snapshot(client)
                        _require(
                            names == (FOLDER, FILE),
                            "发现临时名称，请在 115 核对后手动复原",
                        )
                        if command.action == "check":
                            ticket = secrets.token_hex(24)
                            self.pending = (
                                ticket,
                                session_key,
                                time.monotonic() + 300,
                                uid,
                                identity,
                            )
                            return {
                                "ticket": ticket,
                                "message": "只读预检通过。已核对专用目录、唯一静音样本、大小及 SHA-1。",
                            }
                        _require(
                            (uid, identity) == pending[3:]
                            and time.monotonic() < pending[2],
                            "账号或对象变化，或预检已过期",
                        )
                        return await _roundtrip(client, identity, command.action)
            except Failure:
                raise
            except ERRORS:
                raise Failure(
                    502, "115 请求异常，请核对授权和测试目录中的实际名称"
                ) from None
