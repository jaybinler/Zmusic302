"""CI 镜像停启探针，仅在隔离的临时资料库和合成来源下执行。"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

from zmusic import catalog, enrichment, online, providers
from zmusic.batch import Batches, BatchRequest


async def _probe():
    root = Path("/data/recovery")
    root.mkdir(exist_ok=True)
    first = not (root / "library.db").exists()
    c = catalog.Catalog(root)
    sample = {"artist": "甲", "album": "专辑", "duration": "180"}
    calls = []

    async def db(fn, *args):
        return await asyncio.to_thread(c.run, fn, *args)

    async def fake(src, query, timeout):
        title = query.split()[0]
        calls.append(title)
        if first and title == "二":
            print("READY_TO_STOP", flush=True)
            await asyncio.Event().wait()
        return [
            dict(
                sample,
                title=title,
                source=src,
                id=title,
                lyrics="[00:05.00]示例",
                synced=True,
            )
        ]

    providers.fetch = fake
    app = Batches(
        online.Online(SimpleNamespace(db=db, control=asyncio.Lock(), restoring=False))
    )
    cmd = BatchRequest(
        action="preview", scope="a", fields=["lyrics"], delay=1, auto=True
    )
    if first:
        for sid in ("一", "二"):
            for source in ("原曲", "getSong"):
                await db(catalog._put, "a", sid, source, dict(sample, title=sid))
            await db(catalog._put, "a", sid, "资源", {"内嵌歌词": "无资源"})
        await db(
            enrichment.preferences,
            online.Request(action="configure", source="lrc", enabled=True),
        )
        preview = await app.execute(cmd)
        await app.execute(
            cmd.model_copy(update={"action": "start", "token": preview["token"]})
        )
        await app.job
        raise RuntimeError("未在第二首等待期间中断")

    view = cmd.model_copy(update={"action": "view"})
    state = await app.execute(view)
    assert state["jobs"][0]["state"] == "中断"
    assert state["counts"] == {"成功": 1, "待执行": 1}
    await app.execute(
        cmd.model_copy(update={"action": "resume", "batch": state["batch"]})
    )
    await asyncio.wait_for(app.job, 10)
    assert calls == ["二"] and (await app.execute(view))["counts"] == {"成功": 2}
    assert (
        await db(
            lambda conn: conn.execute("SELECT COUNT(*) FROM online_events").fetchone()[
                0
            ]
        )
        == 2
    )
    print("BATCH_RECOVERED")


if __name__ == "__main__":
    asyncio.run(_probe())
