"""目录批量同步与中断恢复。仅运行内存云盘。"""

import sqlite3
from contextlib import closing

import pytest
from test_release_0435 import disk  # noqa: F401
from test_release_0436 import _call
from test_writeback import library  # noqa: F401
from write_batch_probe import prepare, simulate

from zmusic import drive_batch, drive_recovery, original_store


def test_partition():
    rows = [(i,) for i in range(43)]
    sel = {i: (i, f"artist/{i % 2}/track{i}") for i in range(43)}
    groups = drive_batch.partition(rows, sel)
    assert len(set(groups.values())) == 4
    assert groups[0] == groups[38] != groups[40]
    assert groups[0] != groups[1]
    assert not drive_batch.partition(rows[:1], sel)


@pytest.mark.parametrize("mode", ["ok", "partial_move", "partial_rename", "changed"])
def test_directory(disk, monkeypatch, mode):  # noqa: F811
    q, calls, folder = prepare(disk, monkeypatch, 3)
    ops = []

    async def post(client, op, data):
        ops.append(op)
        if mode == "partial_move" and op == "move" and len(data) == 4:
            data = {k: v for k, v in data.items() if k != "fid[2]"}
        if mode == "partial_rename" and op == "batch_rename" and len(data) == 3:
            data = dict(list(data.items())[:2])
        await simulate(disk, client, op, data)

    monkeypatch.setattr(drive_recovery, "_post", post)
    if mode == "changed":
        from zmusic import drive_sync

        async def upload(*args):
            fid = await disk.upload(*args)
            if disk.uploads == 3:
                disk.rows[3][0]["sha"] = "0" * 40
            return fid

        monkeypatch.setattr(drive_sync, "_upload", upload)
    assert q.step() and not q.step()
    result = _call(q, "status")
    assert result["parts"] == result["finishedParts"] == 1
    if mode == "ok":
        assert result["counts"] == {"done": 3}, result
        assert ops.count("move") == ops.count("batch_rename") == 1
        assert len(calls) < 95
        for row in disk.rows[3]:
            assert original_store._hash(folder / row["n"]) == row["sha"]
    else:
        assert result["counts"] == {"done": 2, "failed": 1}, result
        assert len([r for r in disk.rows[3] if not r["n"].startswith("z302-")]) == 3
        if mode == "changed":
            assert disk.rows[3][0]["sha"] == "0" * 40
        else:
            _call(q, "retry", job=result["id"])
            assert q.step() and not q.step()
            assert _call(q, "status")["counts"] == {"done": 1}
            assert disk.uploads == 3


def test_old_retry_only_failed(disk, monkeypatch):  # noqa: F811
    q, _, _ = prepare(disk, monkeypatch, 4)
    with closing(sqlite3.connect(q.path)) as db, db:
        db.execute("DELETE FROM directory_parts")
        db.execute("UPDATE jobs SET state='done'")
        db.execute("UPDATE entries SET state='failed', detail='provider_response'")
        db.execute(
            "UPDATE entries SET state='done', detail='ok' WHERE track=(SELECT min(track) FROM entries)"
        )

    async def post(client, op, data):
        await simulate(disk, client, op, data)

    monkeypatch.setattr(drive_recovery, "_post", post)
    _call(q, "retry", job=1)
    assert q.step() and not q.step()
    assert _call(q, "status")["counts"] == {"done": 3}
    assert _call(q, "status")["parts"] == 1
    assert _call(q, "detail", job=1)["counts"] == {"done": 1, "failed": 3}
    assert disk.uploads == 3


def test_pause_after_upload(disk, monkeypatch):  # noqa: F811
    from zmusic import drive_sync

    q, _, _ = prepare(disk, monkeypatch, 3)

    async def upload(*args):
        fid = await disk.upload(*args)
        if disk.uploads == 1:
            _call(q, "pause", job=1)
        return fid

    async def post(client, op, data):
        await simulate(disk, client, op, data)

    monkeypatch.setattr(drive_sync, "_upload", upload)
    monkeypatch.setattr(drive_recovery, "_post", post)
    assert q.step() and not q.step()
    assert _call(q, "status")["counts"] == {"pending": 3} and disk.uploads == 1
    _call(q, "resume", job=1)
    assert q.step() and not q.step()
    assert _call(q, "status")["counts"] == {"done": 3}
    assert disk.uploads == 3


def test_lyrics_and_repeat_keep_first(disk, monkeypatch):  # noqa: F811
    from test_writeback import SCOPE, Edit, batch_store, digest, enrichment, scan

    q, _, folder = prepare(disk, monkeypatch, 2)
    _call(q, "cancel", job=1)

    def start():
        page = scan(q.service)
        plan = _call(
            q,
            "preview",
            session=page["session"],
            kind="write",
            tracks=[k for k, v in q.service.selection.items() if v[0] != "song"],
        )
        _call(q, "start", ticket=plan["ticket"])
        assert q.step() and not q.step()
        assert _call(q, "status")["counts"] == {"done": 2}, _call(q, "status")

    def add(db):
        for i in range(2):
            name = f"{i}.lrc"
            side = folder / name
            side.write_bytes(b"original")
            disk.add(3, name, side)
            track = db.execute(
                "SELECT id FROM tracks WHERE sid=?", (str(i),)
            ).fetchone()[0]
            sample = f"[00:01.00]test-{i}"
            db.execute(
                "INSERT INTO online_resources VALUES(?,?)", (digest(sample), sample)
            )
            event = db.execute(
                "INSERT INTO online_events(track,field,decision,resource,evidence,stamp) VALUES(?,'lyrics','确认',?,?,1)",
                (track, digest(sample), '{"id":"fixture","source":"人工"}'),
            )
            db.execute(
                "INSERT INTO online_current VALUES(?,'lyrics',?)",
                (track, event.lastrowid),
            )

    async def post(client, op, data):
        await simulate(disk, client, op, data)

    monkeypatch.setattr(drive_recovery, "_post", post)
    disk.db.run(add)
    first = {r["fid"] for r in disk.rows[3]}
    start()
    assert disk.uploads == 4
    for i in range(2):
        sid = str(i)
        state = disk.db.run(enrichment.snapshot, SCOPE, sid)
        disk.db.run(
            batch_store.manual,
            Edit(
                action="edit",
                scope=SCOPE,
                sid=sid,
                version=state["version"],
                fields=["genre"],
                value="test genre",
            ),
        )
    start()
    assert disk.uploads == 6
    assert {
        r["fid"]
        for parent, rows in disk.rows.items()
        if parent != 3
        for r in rows
        if "fid" in r
    } == first
    assert len(disk.rows[3]) == 4
