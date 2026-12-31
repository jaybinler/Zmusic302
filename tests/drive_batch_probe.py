"""手动验证两个静音文件的批量移动、改名和移回，仅写独立随机目录。"""

import asyncio
import os
import secrets
import tempfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import httpx

from zmusic import cloud, drive_check, drive_sync, write_guard
from zmusic.drive_recovery import directory
from zmusic.drive_trial import FOLDER, SAMPLE, SHA
from zmusic.settings import Failure


async def _verify(client, parent, expected):
    rows = await drive_check.listing(client, parent)
    drive_check.require(
        len(rows) == len(expected)
        and all(
            str(r.get("fid")) in expected
            and expected[str(r["fid"])] == r["n"]
            and r["sha"].lower() == SHA
            and int(r["s"]) == len(SAMPLE)
            for r in rows
        ),
        "测试对象不一致，保留现场",
    )


async def _post(client, op, data):
    result = await cloud._json(client, "POST", drive_check.BASE + "/" + op, data=data)
    drive_check.require(result.get("state") is True, "操作未确认")
    await asyncio.sleep(1)


async def _run():
    source = SimpleNamespace(
        token_file="secrets/tgtodrive_token",
        base_url=os.environ["ZMUSIC_TRIAL_ORIGIN"],
        cookie_field="cookie",
    )
    async with httpx.AsyncClient(trust_env=False, timeout=10) as auth:
        cookie, _ = await cloud._authorize(auth, source)
    async with httpx.AsyncClient(
        trust_env=False,
        timeout=15,
        headers={"Cookie": cookie, "User-Agent": drive_sync.UA},
    ) as client:
        root = await directory(client, PurePosixPath("/" + FOLDER))
        name = "batch-" + secrets.token_hex(8)
        print("测试目录", name, flush=True)
        drive_check.require(
            not drive_check.unique(await drive_check.listing(client, root), name),
            "目录已存在",
        )
        await _post(client, "add", {"pid": root, "cname": name})
        group = int(
            drive_check.unique(await drive_check.listing(client, root), name)["cid"]
        )
        await _verify(client, group, {})
        ids = []
        for sub in ("source", "target"):
            await _post(client, "add", {"pid": group, "cname": sub})
            ids.append(
                int(
                    drive_check.unique(await drive_check.listing(client, group), sub)[
                        "cid"
                    ]
                )
            )
            await _verify(client, ids[-1], {})
        src, dst = ids
        expected = {}
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(2):
                file = Path(tmp) / f"sample-{i}.mp3"
                file.write_bytes(SAMPLE)
                await drive_sync._upload(client, file, src, file, len(SAMPLE))
                await asyncio.sleep(1)
                row = drive_check.unique(
                    await drive_check.listing(client, src), file.name, True
                )
                expected[str(row["fid"])] = file.name
        drive_check.require(len(expected) == 2, "样本身份重复")
        await _verify(client, src, expected)
        move = {f"fid[{i}]": key for i, key in enumerate(expected)}
        await _post(client, "move", {"pid": dst, **move})
        await _verify(client, src, {})
        await _verify(client, dst, expected)
        print("批量移动通过", flush=True)
        for names in ({key: "new-" + v for key, v in expected.items()}, expected):
            await _post(
                client,
                "batch_rename",
                {f"files_new_name[{key}]": v for key, v in names.items()},
            )
            await _verify(client, dst, names)
        print("批量改名通过", flush=True)
        await _post(client, "move", {"pid": src, **move})
        await _verify(client, dst, {})
        await _verify(client, src, expected)
        print("移回通过")


if __name__ == "__main__":
    try:
        with write_guard.batch(phase="隔离测试"):
            asyncio.run(_run())
    except (
        Failure,
        httpx.HTTPError,
        ValueError,
        LookupError,
        OSError,
        TypeError,
    ) as exc:
        print(type(exc).__name__, getattr(exc, "code", ""))
        raise SystemExit(1) from None
