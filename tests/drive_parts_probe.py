"""手动检查现有 115 上传授权。仅在固定试验目录新建空子目录，不提交分片或正式文件。"""

import asyncio
import os
import secrets
from types import SimpleNamespace

import httpx

from zmusic import cloud
from zmusic.drive_check import listing, require, unique
from zmusic.drive_trial import FOLDER
from zmusic.settings import Failure


async def _main():
    source = SimpleNamespace(
        base_url=os.environ["ZMUSIC_TRIAL_ORIGIN"],
        token_file="secrets/tgtodrive_token",
        cookie_field=os.getenv("ZMUSIC_TRIAL_FIELD", "cookie"),
    )
    async with httpx.AsyncClient(trust_env=False, timeout=15) as auth:
        cookie, _ = await cloud._authorize(auth, source)
    async with httpx.AsyncClient(
        headers={"Cookie": cookie}, trust_env=False, timeout=15
    ) as client:
        root = unique(await listing(client, 0), FOLDER)
        require(root, "独立测试目录不存在")
        parent = int(root["cid"])
        name = "Z302-Parts-" + secrets.token_hex(6)
        require(not unique(await listing(client, parent), name), "试验目录已占用")
        result = await cloud._json(
            client,
            "POST",
            "https://webapi.115.com/files/add",
            data={"pid": parent, "cname": name},
        )
        require(result.get("state") is True, "建目录失败")
        await asyncio.sleep(1)
        child = unique(await listing(client, parent), name)
        require(child, "未找到试验目录")
        cid = int(child["cid"])
        require(not await listing(client, cid), "试验目录非空")
        print("试验目录", name)
        for size in (50040, 64 * 1024**2):
            obj = await cloud._json(
                client,
                "POST",
                "https://uplb.115.com/3.0/sampleinitupload.php",
                data={
                    "filename": "ZMusic302-Test.mp3",
                    "filesize": size,
                    "target": f"U_1_{cid}",
                },
            )
            print(
                size,
                "表单授权",
                all(
                    obj.get(k)
                    for k in ("policy", "signature", "object", "accessid", "callback")
                ),
                "分片字段",
                sorted(
                    k
                    for k in obj
                    if any(
                        v in k.lower()
                        for v in (
                            "part",
                            "uploadid",
                            "upload_id",
                            "securitytoken",
                            "secret",
                            "resume",
                        )
                    )
                ),
            )
        require(not await listing(client, cid), "试验目录发生变化")
        print("回读为空，未提交文件")


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except (httpx.HTTPError, Failure, ValueError, KeyError, OSError) as exc:
        print(type(exc).__name__, exc.code if isinstance(exc, Failure) else "试验失败")
        raise SystemExit(1) from None
