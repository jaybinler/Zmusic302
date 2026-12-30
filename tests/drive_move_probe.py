"""仅手动执行的 115 静音副本往返实验。没有任意目标参数，不删除对象。"""

import asyncio
import hashlib
import os
import secrets
from types import SimpleNamespace

import httpx

from zmusic import cloud
from zmusic.drive_check import BASE, listing, require, unique
from zmusic.drive_trial import FILE, FOLDER, SAMPLE, SHA
from zmusic.settings import Failure


def _fp(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:10]


def _identity(row):
    require(
        int(row["s"]) == len(SAMPLE) and row["sha"].lower() == SHA and row["pc"],
        "静音样本不符",
    )
    return str(row["fid"]), row["pc"]


def _history(rows):
    return sorted(
        tuple(str(r.get(k)) for k in ("fid", "n", "pc", "sha", "s", "tp", "te"))
        for r in rows
        if "fid" in r
    )


async def _post(client, endpoint, data):
    try:
        reply = await cloud._json(client, "POST", BASE + "/" + endpoint, data=data)
        print(endpoint, reply.get("state"), str(reply.get("errno", ""))[:8], flush=True)
    except (httpx.HTTPError, Failure, ValueError):
        print(endpoint, "响应异常，复查实际状态")
    await asyncio.sleep(1)


async def _mkdir(client, parent, name):
    require(not unique(await listing(client, parent), name), "目录已存在")
    await _post(client, "add", {"pid": parent, "cname": name})
    row = unique(await listing(client, parent), name)
    require(row and int(row["cid"]) > 0, "建目录未确认")
    cid = int(row["cid"])
    require(not await listing(client, cid), "新目录非空")
    print(name, _fp(cid), flush=True)
    return cid


async def _move(client, src, dst, sample, collision=False):
    ident = _identity(sample)
    before = await listing(client, src)
    target = await listing(client, dst)
    require(
        len(before) == 1
        and _identity(before[0]) == ident
        and len(target) == int(collision),
        "移动前状态变化",
    )
    if collision:
        require(
            target[0]["n"] == sample["n"] and _identity(target[0]) != ident,
            "冲突样本不符",
        )
    await _post(client, "move", {"pid": dst, "fid[0]": ident[0]})
    left = await listing(client, src)
    right = await listing(client, dst)
    if (
        collision
        and _history(left) == _history(before)
        and _history(right) == _history(target)
    ):
        print("重名移动被阻止")
        return None
    known = {_identity(r) for r in target}
    fresh = [r for r in right if _identity(r) not in known]
    require(
        not left and len(right) == len(target) + 1 and len(fresh) == 1, "移动结果异常"
    )
    row = fresh[0]
    print(
        "移动回读",
        row["n"],
        list(map(_fp, _identity(row))),
        "ID/PC相同",
        tuple(a == b for a, b in zip(ident, _identity(row))),
        flush=True,
    )
    require(collision or row["n"] == sample["n"], "非预期名称")
    return row


async def _upload(client, dest):
    require(not await listing(client, dest), "上传目标非空")
    obj = await cloud._json(
        client,
        "POST",
        "https://uplb.115.com/3.0/sampleinitupload.php",
        data={"filename": FILE, "filesize": len(SAMPLE), "target": f"U_1_{dest}"},
    )
    print("upload fields", list(obj.keys()))
    host = obj["host"]
    if host.startswith("http://"):
        host = "https://" + host[7:]
    require(cloud.hostname(host).endswith(".aliyuncs.com"), "上传主机异常")
    data = {
        "name": FILE,
        "key": obj["object"],
        "policy": obj["policy"],
        "OSSAccessKeyId": obj["accessid"],
        "success_action_status": "200",
        "callback": obj["callback"],
        "signature": obj["signature"],
    }
    async with httpx.AsyncClient(trust_env=False, timeout=20) as uploader:
        response = await uploader.post(
            host, data=data, files={"file": (FILE, SAMPLE, "audio/mpeg")}
        )
        print("upload", response.status_code)
    await asyncio.sleep(1)
    rows = await listing(client, dest)
    require(len(rows) == 1 and rows[0]["n"] == FILE and _identity(rows[0]), "上传失败")
    return rows[0]


async def _run(client, uid):
    home = int(unique(await listing(client, 0), FOLDER)["cid"])
    rows = await listing(client, home)
    require(not rows, "预期空测试目录，现场变化")
    name = "Z302-MoveTest-" + secrets.token_hex(5)
    root = await _mkdir(client, home, name)
    dirs = []
    for kind in ("music", "music_bak"):
        parent = root
        for segment in (kind, "测试歌手", "测试专辑"):
            parent = await _mkdir(client, parent, segment)
        dirs.append(parent)
    src, dst = dirs
    await _post(client, "add", {"pid": root, "cname": "music"})
    print("重复建目录回读", [r["n"] for r in await listing(client, root)])
    sample = await _upload(client, src)
    print("初始", sample["n"], list(map(_fp, _identity(sample))), len(SAMPLE), SHA[:12])
    moved = await _move(client, src, dst, sample)
    back = await _move(client, dst, src, moved)
    require(_identity(back) == _identity(sample), "往返身份变化")
    await _upload(client, dst)
    conflict = await _move(client, src, dst, back, True)
    if conflict:
        require(
            _identity(conflict) == _identity(sample) and not await listing(client, src),
            "冲突后身份不明",
        )
        await _post(client, "move", {"pid": src, "fid[0]": conflict["fid"]})
        (returned,) = await listing(client, src)
        require(_identity(returned) == _identity(sample), "移回失败")
        if returned["n"] != FILE:
            await _post(
                client, "batch_rename", {f"files_new_name[{returned['fid']}]": FILE}
            )
    (final,) = await listing(client, src)
    require(
        final["n"] == FILE
        and _identity(final) == _identity(sample)
        and len(await listing(client, dst)) == 1,
        "最终状态异常",
    )
    require(_history(await listing(client, home)) == _history(rows), "原现场变化")
    print("测试根目录文件及最终目录核对通过")
    url = await cloud._sign(client, final, len(SAMPLE), uid)
    host = cloud.hostname(url)
    print("CDN", host)
    require(host.endswith((".115cdn.net", ".115.com", ".115cdn.com")), "需核实 CDN")
    async with httpx.AsyncClient(trust_env=False, timeout=20) as reader:
        res = await reader.get(url)
        require(res.status_code == 200 and res.content == SAMPLE, "直链回读不符")
        print("HTTP 200 逐字节相符")


async def _main():
    source = SimpleNamespace(
        token_file="secrets/tgtodrive_token",
        base_url=os.environ["ZMUSIC_TRIAL_ORIGIN"],
        cookie_field=os.getenv("ZMUSIC_TRIAL_FIELD", "cookie"),
    )
    async with httpx.AsyncClient(trust_env=False, timeout=15) as auth:
        cookie, uid = await cloud._authorize(auth, source)
    async with httpx.AsyncClient(
        trust_env=False, headers={"Cookie": cookie}, timeout=15
    ) as client:
        await _run(client, uid)


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except (
        Failure,
        httpx.HTTPError,
        ValueError,
        LookupError,
        TypeError,
        OSError,
    ) as exc:
        print(type(exc).__name__, getattr(exc, "code", ""))
        raise SystemExit(1) from None
