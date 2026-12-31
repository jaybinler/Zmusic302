"""本地临时文件与内存云盘联测，不访问用户账号。"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from test_release_0434 import _cmd, _confirm
from test_writeback import edit, library  # noqa: F401

from zmusic import (
    cloud,
    drive_check,
    drive_recovery,
    drive_sync,
    original_store,
    originals,
)
from zmusic.settings import Failure


class _Disk:
    def __init__(self):
        self.rows = {0: [{"cid": 1, "n": "音乐"}], 1: []}
        self.next = 10
        self.mode = ""
        self.uploads = 0

    def add(self, parent, name, file):
        self.next += 1
        i = str(self.next)
        self.rows[parent].append(
            {
                "n": name,
                "fid": i,
                "pc": "pc" + i,
                "sha": original_store._hash(file),
                "s": file.stat().st_size,
            }
        )
        return i

    async def listing(self, client, parent):
        return self.rows[parent]

    async def upload(self, client, path, parent, file, size):
        self.uploads += 1
        i = self.add(parent, path.name, file)
        if self.mode == "timeout":
            raise TimeoutError
        if self.mode == "wrong":
            self.rows[parent][-1]["sha"] = "0" * 40
        return i

    async def post(self, client, op, data):
        if op == "add":
            self.next += 1
            self.rows[data["pid"]].append({"cid": self.next, "n": data["cname"]})
            self.rows[self.next] = []
            return
        i = data.get("fid[0]") or next(iter(data)).split("[")[1][:-1]
        rows, row = next(
            (rows, r) for rows in self.rows.values() for r in rows if r.get("fid") == i
        )
        if op == "batch_rename":
            name = next(iter(data.values()))
            if (
                self.mode == "lyrics"
                and name == "样本.lrc"
                and row["n"].startswith("z302-new")
            ):
                return
            row["n"] = name
        else:
            rows.remove(row)
            if op == "move":
                if self.mode == "numbered" and data["pid"] != 1:
                    row["n"] = "样本(1).flac"
                self.rows[data["pid"]].append(row)

    def run(self, action="write"):
        cmd = _confirm(self.service, _cmd(self.service, action))
        return originals.execute(self.service, cmd, "admin")["message"]


@pytest.fixture
def disk(library, monkeypatch):  # noqa: F811
    d = _Disk()
    d.service, d.db, d.file, d.out = library
    d.service.library.rt.cfg.tgtodrive = None
    monkeypatch.setenv("ZMUSIC_WRITE_ROOT", str(d.file.parent))
    monkeypatch.setenv("ZMUSIC_115_SYNC", "1")
    monkeypatch.setattr(cloud, "_authorize", AsyncMock(return_value=("test", 1)))
    monkeypatch.setattr(drive_check, "listing", d.listing)
    monkeypatch.setattr(drive_recovery, "_post", d.post)
    monkeypatch.setattr(drive_sync, "_upload", d.upload)
    monkeypatch.setattr(drive_sync, "_play", AsyncMock())
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    edit(d.db, "title", "确认标题")
    return d


def test_legacy_repeat(disk, monkeypatch):
    old = disk.add(1, disk.file.name, disk.file)
    monkeypatch.delenv("ZMUSIC_115_SYNC")
    assert "待同步" in disk.run()
    with pytest.raises(Failure):
        disk.run("sync")
    monkeypatch.setenv("ZMUSIC_115_SYNC", "1")
    stamp = disk.file.stat().st_mtime_ns
    assert "双端已同步" in disk.run("sync")
    assert stamp == disk.file.stat().st_mtime_ns
    backup = disk.rows[disk.rows[0][1]["cid"]]
    first = backup[0].copy()
    assert first["fid"] == old
    edit(disk.db, "genre", "流行")
    assert "双端已同步" in disk.run()
    assert backup == [first] and len(disk.rows[1]) == 1
    assert disk.rows[1][0]["sha"] == original_store._hash(disk.file)
    assert "双端已同步" in disk.run("sync") and disk.uploads == 2
    backup.clear()
    with pytest.raises(Failure):
        disk.run("sync")


@pytest.mark.parametrize("mode", ["timeout", "wrong", "numbered", "lyrics", "play"])
def test_failure(disk, mode):
    disk.mode = mode
    old = disk.add(1, disk.file.name, disk.file)
    if mode == "lyrics":
        disk.file.with_suffix(".lrc").write_bytes(b"original")
    if mode == "play":
        drive_sync._play.side_effect = Failure(409, "Range")
    result = disk.run()
    assert "待重试" in result, result
    assert any(r["n"] == disk.file.name and r["fid"] == old for r in disk.rows[1])
    count = disk.uploads
    disk.mode = ""
    drive_sync._play.side_effect = None
    result = disk.run("sync")
    assert ("待重试" if mode == "wrong" else "双端已同步") in result, result
    assert disk.uploads == count


def test_missing_and_external_change(disk):
    disk.rows = {0: []}
    assert "双端已同步" in disk.run()
    assert len(disk.rows[0]) == 1
    disk.rows[disk.rows[0][0]["cid"]][0]["fid"] = "9999"
    with pytest.raises(Failure):
        disk.run("sync")
    assert disk.uploads == 1


def test_playback_stale_size(disk):
    from zmusic.storage import Store

    old = disk.file.stat().st_size
    disk.add(1, disk.file.name, disk.file)
    store = Store(disk.out.parent)
    disk.service.library.rt.store = store
    path = ("音乐", disk.file.name)
    store.put("cached", "file", path, old, "11", "pc11", 600)
    try:
        assert "双端已同步" in disk.run()
        assert not store.get("cached")
        row = {**disk.rows[1][0], "cid": 1, "s": old + 500}
        # 模拟 MP3 等写入后大小变化的登记。
        import json
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(disk.out.parent / "originals.db")) as db, db:
            state = json.loads(db.execute("SELECT state FROM originals").fetchone()[0])
            state["cloud"]["audio"]["size"] = row["s"]
            db.execute("UPDATE originals SET state=?", (json.dumps(state),))
        assert cloud._registered_size(store, path, old, 1, row) == row["s"]
        assert cloud._registered_size(store, path, old, 2, row) == old
        assert (
            cloud._registered_size(store, path, old, 1, {**row, "fid": "other"}) == old
        )
        assert cloud._registered_size(store, path, old + 1, 1, row) == old + 1
    finally:
        store.db.close()


def test_flag_change_invalidates_ticket(disk, monkeypatch):
    cmd = _confirm(disk.service, _cmd(disk.service))
    monkeypatch.delenv("ZMUSIC_115_SYNC")
    with pytest.raises(Failure):
        originals.execute(disk.service, cmd, "admin")
    assert not list(disk.out.iterdir()) and not disk.uploads


@pytest.mark.parametrize("suffix", [".lrc", ".LRC"])
def test_backup_lrc(disk, suffix):
    side = disk.file.with_suffix(suffix)
    side.write_bytes(b"old")
    disk.add(1, disk.file.name, disk.file)
    disk.add(1, side.name.lower(), side)
    from zmusic.storage import digest

    def add(conn):
        conn.execute(
            "INSERT INTO online_resources VALUES(?,?)",
            (digest("[00:01.00]新歌词"), "[00:01.00]新歌词"),
        )
        event = conn.execute(
            """INSERT INTO online_events(track,field,decision,resource,evidence,stamp) VALUES(1,'lyrics','确认',?,'{"id":"song","source":"人工"}',1)""",
            (digest("[00:01.00]新歌词"),),
        )
        conn.execute(
            "INSERT INTO online_current VALUES(1,'lyrics',?)", (event.lastrowid,)
        )

    disk.db.run(add)
    assert "双端已同步" in disk.run()
    assert {x["n"] for x in disk.rows[disk.rows[0][1]["cid"]]} == {
        disk.file.name,
        side.name.lower(),
    }
    assert side.read_text(encoding="utf8") == "[00:01.00]新歌词"


def test_upload_isolation(tmp_path, monkeypatch):
    from pathlib import PurePosixPath

    import httpx

    file = tmp_path / "test.mp3"
    file.write_bytes(b"audio-data")
    client = httpx.AsyncClient

    async def handler(request):
        if request.url.host == "uplb.115.com":
            assert request.headers["cookie"] == "private"
            assert b"U_1_123" in request.content
            return httpx.Response(
                200,
                json={
                    "host": "http://sample.oss.aliyuncs.com",
                    "object": "a",
                    "policy": "b",
                    "accessid": "c",
                    "callback": "d",
                    "signature": "e",
                },
            )
        assert (
            request.url.host == "sample.oss.aliyuncs.com"
            and request.url.scheme == "https"
        )
        assert "cookie" not in request.headers and b"audio-data" in request.content
        return httpx.Response(200, json={"data": {"file_id": "42"}})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handler), **kw),
    )

    async def check():
        async with httpx.AsyncClient(headers={"Cookie": "private"}) as auth:
            assert (
                await drive_sync._upload(
                    auth, PurePosixPath("/music/test.mp3"), 123, file, 10
                )
                == "42"
            )

    asyncio.run(check())


@pytest.mark.parametrize("wrong", [True, False])
def test_range(tmp_path, monkeypatch, wrong):
    from types import SimpleNamespace

    import httpx

    file = tmp_path / "track.mp3"
    file.write_bytes(b"0123456789")
    client = httpx.AsyncClient

    async def handler(request):
        assert (
            "cookie" not in request.headers and request.headers["range"] == "bytes=5-9"
        )
        return httpx.Response(
            206,
            headers={"Content-Range": "bytes 5-9/10"},
            stream=httpx.ByteStream(b"54321" if wrong else b"56789"),
        )

    monkeypatch.setattr(
        cloud, "_sign", AsyncMock(return_value="https://cdn.test/download")
    )
    monkeypatch.setattr(cloud, "validate", AsyncMock())
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(handler), **kw),
    )
    job = drive_sync._play(
        None,
        1,
        SimpleNamespace(playback=SimpleNamespace(cdn_hosts=[])),
        file,
        {"size": 10, "id": "1", "pc": "a"},
        file,
    )
    if wrong:
        with pytest.raises(Failure):
            asyncio.run(job)
    else:
        asyncio.run(job)


def test_cloud_shared_lrc_blocks_before_nas(disk):
    disk.file.with_suffix(".lrc").write_bytes(b"lrc")
    disk.add(1, "样本.mp3", disk.file)
    with pytest.raises(Failure, match="共用同名歌词"):
        disk.run()
    assert not disk.uploads and not list(disk.out.iterdir())


def test_race_preserves_both_versions(disk, monkeypatch):
    first = disk.add(1, disk.file.name, disk.file)

    async def conflict(client, op, data):
        if op == "batch_rename" and next(iter(data.values())) == disk.file.name:
            disk.add(1, disk.file.name, disk.file)
            return
        await disk.post(client, op, data)

    monkeypatch.setattr(drive_recovery, "_post", conflict)
    assert "人工复核" in disk.run()
    assert disk.rows[disk.rows[0][1]["cid"]][0]["fid"] == first
    assert len(disk.rows[1]) == 2
    with pytest.raises(Failure, match="人工核对"):
        disk.run("sync")
