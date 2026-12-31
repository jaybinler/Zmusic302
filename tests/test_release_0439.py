"""v0.4.39：本地模拟 115 受限、重启、历史任务及切换中断。"""

import asyncio
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock

import httpx
import pytest
from test_release_0435 import disk  # noqa: F401
from test_release_0436 import _call, _finish, _start
from test_writeback import library  # noqa: F401

from zmusic import cloud, drive_check, drive_recovery, write_guard
from zmusic.settings import Failure
from zmusic.write_queue import Queue


def due(q):
    with closing(sqlite3.connect(q.path)) as db, db:
        db.execute("UPDATE write_wait SET until=0")


@pytest.mark.parametrize(
    "status,method,count",
    [
        (405, "GET", 1),
        (429, "GET", 1),
        (503, "GET", 2),
        (502, "POST", 1),
        (405, "POST", 1),
    ],
)
def test_http(status, method, count, monkeypatch):
    calls = []
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    def reply(req):
        calls.append(req.method)
        return httpx.Response(
            status, headers={"Retry-After": "123"} if status == 429 else {}
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            await cloud._json(client, method, drive_check.BASE)

    with write_guard.batch() as guard, pytest.raises(Failure):
        asyncio.run(run())
    assert str(status) in guard.reason and guard.delay == (123 if status == 429 else 0)
    assert calls == [method] * count
    assert write_guard.current() is None


def test_batch_50(disk, monkeypatch):  # noqa: F811
    q = Queue(disk.service)
    job = _start(q, "write")["id"]
    with closing(sqlite3.connect(q.path)) as db, db:
        db.execute("DELETE FROM entries")
        db.executemany(
            "INSERT INTO entries VALUES(1,?,'test','','','','pending','')",
            [(i,) for i in range(1, 51)],
        )

    def run(job, row):
        if row["track"] == 4:
            write_guard.current().stop("115 目录查询", "HTTP 405")
        return "ok"

    monkeypatch.setattr(q, "_run", run)
    for _ in range(4):
        assert q.step()
    assert not q.step()
    data = _call(q, "detail", job=job)
    assert data["counts"] == {"done": 3, "pending": 47} and data["automatic"]
    assert data["review"]
    assert data["state"] == "paused" and "HTTP 405" in data["reason"]
    q = Queue(disk.service)
    _call(q, "pause", job=job)
    due(q)
    assert not q.step()
    _call(q, "resume", job=job)

    async def denied(job):
        write_guard.current().stop("115 目录查询", "HTTP 429", 35)

    monkeypatch.setattr(q, "_probe", denied)
    assert not q.step()
    assert "429" in _call(q, "status")["reason"]
    _call(q, "cancel", job=job)
    assert _call(q, "status")["counts"] == {"done": 3, "cancelled": 47}


@pytest.mark.parametrize("phase", ["before", "moved", "renamed", "foreign", "legacy"])
def test_resume(disk, monkeypatch, phase):  # noqa: F811
    first = disk.add(1, disk.file.name, disk.file)
    q = Queue(disk.service)
    job = _start(q, "write")["id"]

    async def interrupt(client, op, data):
        if phase == "before" and op == "move":
            write_guard.current().stop("115 目录查询", "HTTP 405")
        await disk.post(client, op, data)
        if (op == "move" and phase in ("moved", "foreign", "legacy")) or (
            op == "batch_rename" and phase == "renamed"
        ):
            write_guard.current().stop("115 目录查询", "HTTP 405")

    with monkeypatch.context() as patch:
        patch.setattr(drive_recovery, "_post", interrupt)
        assert q.step()
    state = _call(q, "status")
    assert state["counts"] == {"pending": 1} and state["state"] == "paused", state
    stamp = disk.file.stat().st_mtime_ns
    q = Queue(disk.service)
    if phase == "foreign":
        disk.add(1, disk.file.name, disk.file)
        before = str(disk.rows)
    if phase == "legacy":
        with closing(sqlite3.connect(q.path)) as db, db:
            db.execute("DELETE FROM write_wait")
            db.execute("UPDATE jobs SET state='done'")
            db.execute(
                "UPDATE entries SET state='failed',detail='provider_response · 回退冲突，人工复核'"
            )
        _call(q, "retry", job=job)
    else:
        due(q)
    result = _finish(q, phase != "foreign")
    if phase == "foreign":
        assert str(disk.rows) == before and "人工复核" in result["rows"][0]["detail"]
    assert disk.file.stat().st_mtime_ns == stamp and disk.uploads == 1
    assert [r["fid"] for r in disk.rows[disk.rows[0][1]["cid"]]] == [first]
    if phase != "foreign":
        assert [r["n"] for r in disk.rows[1]] == [disk.file.name]


def test_preflight_cache_never_used_at_commit(disk, monkeypatch):  # noqa: F811
    disk.add(1, disk.file.name, disk.file)
    calls = []

    async def listing(client, parent):
        calls.append(parent)
        return disk.rows[parent]

    monkeypatch.setattr(drive_check, "listing", listing)

    async def lookup():
        return await drive_check._lookup(None, {}, "/音乐/" + disk.file.name)

    with write_guard.batch(preview=True, directories={}) as guard:
        original = asyncio.run(lookup())
        assert asyncio.run(lookup()) == original
        assert calls == [0, 1, 1]
        disk.rows[0][0]["n"] = "已改名"
        guard.preview = False
        assert asyncio.run(lookup()) is None and calls[-1] == 0


def test_retry_read_once(monkeypatch):
    calls = []
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    def reply(req):
        calls.append(req.method)
        if len(calls) == 1:
            raise httpx.ReadTimeout("offline")
        return httpx.Response(200, json={"ok": True})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            return await cloud._json(client, "GET", drive_check.BASE)

    with write_guard.batch() as guard:
        assert asyncio.run(run())["ok"]
        assert not guard.reason and calls == ["GET", "GET"]


def test_probe_account_change(disk, monkeypatch):  # noqa: F811
    q = Queue(disk.service)
    _start(q, "write")

    async def refuse(client, parent):
        write_guard.current().stop("115 目录查询", "HTTP 405")

    monkeypatch.setattr(drive_check, "listing", refuse)
    assert q.step()
    due(q)
    monkeypatch.setattr(cloud, "_authorize", AsyncMock(return_value=("test", 2)))
    assert not q.step()
    state = _call(q, "status")
    assert not state["automatic"] and "账号已变化" in state["reason"]
    assert not disk.uploads


def test_legacy_interrupted_during_recheck(disk, monkeypatch):  # noqa: F811
    from zmusic import drive_sync

    first = disk.add(1, disk.file.name, disk.file)
    q = Queue(disk.service)
    job = _start(q, "write")["id"]
    with monkeypatch.context() as patch:
        patch.setattr(
            drive_sync,
            "transfer",
            AsyncMock(side_effect=Failure(502, "provider_response")),
        )
        patch.setattr(
            drive_sync,
            "reverse",
            AsyncMock(side_effect=Failure(502, "provider_response")),
        )
        assert "回退冲突" in _finish(q, False)["rows"][0]["detail"]
    _call(q, "retry", job=job)

    async def refuse(client, parent):
        write_guard.current().stop("115 目录查询", "HTTP 405")

    with monkeypatch.context() as patch:
        patch.setattr(drive_check, "listing", refuse)
        assert q.step()
    assert _call(q, "status")["state"] == "paused"
    due(q)
    _finish(Queue(disk.service))
    assert disk.uploads == 1 and disk.rows[disk.rows[0][1]["cid"]][0]["fid"] == first
