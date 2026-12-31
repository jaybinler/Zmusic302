"""离线长测。使用 pytest tests/write_batch_probe.py -s 单独运行，无需 NAS 或 115 凭据。"""

import contextlib
import sqlite3

from test_release_0435 import disk  # noqa: F401
from test_release_0436 import Queue, _call
from test_writeback import (
    SCOPE,
    Edit,
    batch_store,
    catalog,
    digest,
    enrichment,
    library,  # noqa: F401
)

from zmusic import drive_check, drive_recovery, original_store, write_guard
from zmusic.writeback import Request


def prepare(disk, monkeypatch, size=50):  # noqa: F811
    """在临时目录建立指定数量的合成样本，生成跨页队列。"""
    db = disk.db
    disk.rows[1] = [{"cid": 2, "n": "artist"}]
    disk.rows[2] = [{"cid": 3, "n": "album"}]
    disk.rows[3] = []
    for i in range(size):
        rel = "artist/album/" + str(i) + ".flac"
        local = disk.file.parent / rel
        local.parent.mkdir(exist_ok=True, parents=True)
        local.write_bytes(disk.file.read_bytes())
        sid = str(i)
        db.run(
            catalog._put,
            SCOPE,
            sid,
            "getSong",
            {"title": "old"},
            digest("/Music/" + rel, str(local.stat().st_size)),
        )
        state = db.run(enrichment.snapshot, SCOPE, sid)
        db.run(
            batch_store.manual,
            Edit(
                action="edit",
                scope=SCOPE,
                sid=sid,
                version=state["version"],
                fields=["title"],
                value="new title",
            ),
        )
        disk.add(3, local.name, local)
    calls = []

    async def counted(client, parent):
        calls.append(parent)
        return disk.rows[parent]

    monkeypatch.setattr(drive_check, "listing", counted)
    q = Queue(disk.service)
    page = q.service.execute(Request(action="scan", scope=SCOPE))
    while page["more"]:
        page = q.service.execute(
            Request(
                action="page",
                scope=SCOPE,
                after=page["rows"][-1]["id"],
                session=page["session"],
            )
        )
    plan = _call(
        q,
        "preview",
        session=page["session"],
        kind="write",
        tracks=[k for k, v in q.service.selection.items() if v[0] != "song"],
    )
    job = _call(q, "start", ticket=plan["ticket"])
    assert job["counts"] == {"pending": size}, job
    return q, calls, local.parent


async def simulate(disk, client, op, data):  # noqa: F811
    """内存云盘按提交的 ID 数组模拟批量操作。"""
    if op == "move":
        for key, value in data.items():
            if key.startswith("fid["):
                await disk.post(client, op, {"pid": data["pid"], "fid[0]": value})
    elif op == "batch_rename":
        for key, value in data.items():
            await disk.post(client, op, {key: value})
    else:
        await disk.post(client, op, data)


def test_resume_fifty_tracks(disk, monkeypatch):  # noqa: F811
    """第 2 批移动后模拟 405，重启后复核项目和全部文件摘要。"""
    q, calls, folder = prepare(disk, monkeypatch)
    moved = []

    async def interrupt(client, op, data):
        await simulate(disk, client, op, data)
        if op == "move":
            moved.extend(v for k, v in data.items() if k.startswith("fid["))
            if len(moved) == 40:
                write_guard.current().stop("115 目录查询", "HTTP 405")

    monkeypatch.setattr(drive_recovery, "_post", interrupt)
    assert q.step()
    assert q.step()
    snapshot = _call(q, "status")
    print("COOLING", snapshot["counts"], snapshot["reviewCount"])
    assert snapshot["reviewCount"] == 20
    assert (
        snapshot["counts"] == {"done": 20, "pending": 30}
        and snapshot["state"] == "paused"
    )
    stamps = {p: p.stat().st_mtime_ns for p in folder.glob("*.flac")}
    with contextlib.closing(sqlite3.connect(q.path)) as db, db:
        db.execute("UPDATE write_wait SET until=0")
    q = Queue(disk.service)
    for _ in range(51):
        if not q.step():
            break
    print("LIST_CALLS", len(calls))
    assert _call(q, "status")["counts"] == {"done": 50}, _call(q, "status")
    assert len(moved) == len(set(moved)) == 50 and disk.uploads == 50
    assert len(disk.rows[3]) == 50
    for row in disk.rows[3]:
        assert row["sha"] == original_store._hash(folder / row["n"])
    assert sum(p.stat().st_mtime_ns == t for p, t in stamps.items()) == 40
    print(
        "DONE",
        _call(q, "status")["counts"],
        "unique backups",
        len(set(moved)),
        "uploads",
        disk.uploads,
    )
