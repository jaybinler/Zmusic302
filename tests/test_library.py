"""离线验证资料库、标签区间和播放隔离。"""

import asyncio
import io
import struct
import time
from pathlib import Path

import httpx
import pytest
from mutagen.id3 import APIC, ID3, TIT2, TPE1, USLT
from PIL import Image

from zmusic import catalog, gateway, library, tags
from zmusic.runtime import Runtime
from zmusic.settings import Failure


@pytest.fixture
def rt(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_bytes(Path("config.example.yaml").read_bytes())
    state = Runtime(path, tmp_path)
    state.cfg.mappings[0].mount_115_dir = "/mount"
    state.library = library.Library(state)
    yield state
    state.store.db.close()


def test_backup_and_scope(rt):
    cat = rt.library.catalog

    def overview():
        return cat.run(cat.overview, "a", "同名", "", False, 0)

    for sid in ("1", "2", "1"):
        cat.run(
            catalog._put,
            "a",
            sid,
            "getSong",
            {
                "title": "同名",
                "artist": "甲",
                "album": "合辑",
                "albumId": "42",
                "discNumber": sid,
            },
            "hash",
        )
    first = overview()
    assert first["stats"] == [2, 1, 1]
    assert not cat.run(catalog._put, "a", "1", "getSong", {"title": "错误"}, "other")
    assert cat.run(cat.overview, "a", "", "artist", False, 0)["total"] == 0
    assert cat.run(cat.overview, "a", "", "", True, 0)["total"] == 1
    with pytest.raises(Failure):
        cat.run(catalog.detail, "b", 1)
    cat.run(catalog._put, "b", "1", "getSong", {"title": "同名"})
    backup = cat.run(cat.maintain, "backup", "")["backup"]
    cat.run(catalog._put, "a", "3", "getSong", {"title": "同名"})
    assert overview()["total"] == 3
    rt.store.clear("all")
    cat = catalog.Catalog(rt.path.parent)
    cat.run(cat.maintain, "restore", backup)
    assert overview()["stats"] == first["stats"]
    assert cat.run(catalog.detail, "a", 1)["values"]["getSong"]["discNumber"] == "1"
    with pytest.raises(Failure):
        cat.run(cat.maintain, "restore", "../config.yaml")


def test_report(rt):
    cat = rt.library.catalog
    cat.run(catalog._put, "a", "1", "原曲", {"title": "歌", "artist": "甲"})
    cat.run(catalog._put, "a", "1", "getSong", {"title": "歌"})
    cat.run(catalog._put, "a", "2", "getSong", {"title": "现场版"})
    cat.run(catalog._put, "a", "1", "音流", {"title": ""})
    result = cat.run(catalog.report, "a")
    assert result["原曲"]["artist"] == [1, 0, 0]
    assert result["getSong"]["artist"] == [2, 2, 1]
    assert result["音流"] == {"title": [1, 1, 1]}
    assert "albumId" not in result["原曲"]


def sample(ext):
    if ext == "mp3":
        buf = io.BytesIO()
        audio = ID3()
        audio.add(TIT2(encoding=3, text="中文"))
        audio.add(TPE1(encoding=3, text="歌手"))
        audio.add(USLT(encoding=3, text="歌词"))
        image = io.BytesIO()
        Image.new("RGB", (2, 2)).save(image, "PNG")
        audio.add(APIC(mime="image/png", data=image.getvalue()))
        audio.save(buf)
        return buf.getvalue() + bytes(400000)
    if ext == "flac":
        key = "TITLE=中文".encode()
        comments = struct.pack("<III", 0, 1, len(key)) + key
        return (
            b"fLaC"
            + struct.pack(">I", 34)
            + bytes(10)
            + ((44100 << 44) + 44100).to_bytes(8, "big")
            + bytes(16)
            + struct.pack(">I", 0x84000000 + len(comments))
            + comments
            + bytes(400000)
        )

    def atom(k, b):
        return struct.pack(">I", len(b) + 8) + k + b

    track = atom(
        b"trak",
        atom(
            b"mdia",
            atom(b"hdlr", bytes(8) + b"soun")
            + atom(b"mdhd", bytes(12) + struct.pack(">II", 1, 60)),
        ),
    )
    title = atom(b"\xa9nam", atom(b"data", struct.pack(">II", 1, 0) + "中文".encode()))
    return atom(b"mdat", bytes(400000)) + atom(
        b"moov", track + atom(b"udta", atom(b"meta", bytes(4) + atom(b"ilst", title)))
    )


def ranged(data, status=206):
    def handler(req):
        start, end = map(int, req.headers["range"][6:].split("-"))
        return httpx.Response(
            status,
            headers={"Content-Range": f"bytes {start}-{end}/{len(data)}"},
            stream=httpx.ByteStream(data[start : end + 1]),
        )

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("ext", ["mp3", "flac", "m4a"])
def test_local_tags(ext):
    data = sample(ext)
    meter = [0]
    with ranged(data) as c:
        reader = tags.Ranges(
            c, "https://example.invalid", len(data), meter, time.monotonic() + 10
        )
        values = tags.parse(reader, ext)
        assert values["title"] == "中文"
        if ext == "mp3":
            assert values["lyrics"] == "歌词" and values["preview"].startswith(
                "data:image/png"
            )
        assert 0 < meter[0] < len(data)


@pytest.mark.parametrize(
    "status,length,code",
    [
        (200, 400000, "invalid_range"),
        (206, 100, "range_limit"),
        (206, 399999, "invalid_range"),
    ],
)
def test_refuse_full(status, length, code):
    with ranged(bytes(400000), status) as c, pytest.raises(Failure) as err:
        tags.Ranges(
            c, "https://example.invalid", length, [0], time.monotonic() + 10
        ).read(1)
    assert err.value.code == code


def test_task(rt, monkeypatch):
    lib = rt.library
    song = {
        "id": "1",
        "title": "中文",
        "path": "/mount/test.mp3",
        "size": 400000,
        "coverArt": "cover",
    }

    async def request(c, auth, route, **params):
        if route == "search3":
            return {
                "searchResult3": {"song": [] if params.get("songOffset") else [song]}
            }
        if route == "getCoverArt":
            return True
        if route == "getLyricsBySongId":
            raise Failure(422, "unsupported")
        return {"song": song}

    async def resolve(cfg, path, size, ua):
        assert path[-1] == "test.mp3"
        return "https://example.invalid/url"

    async def validate(*args):
        pass

    def extract(url, size, ext, meter, deadline):
        assert ext == "mp3"
        meter[0] = 65536
        return {"artist": "歌手"}

    monkeypatch.setattr(library, "_request", request)
    monkeypatch.setattr(library.cloud, "resolve", resolve)
    monkeypatch.setattr(library.cloud, "validate", validate)
    monkeypatch.setattr(tags, "extract", extract)

    async def go():
        async def run(a, **kw):
            return await lib.execute(library.Command(action=a, **kw))

        creds = {"user": "u", "password": "private-password"}
        start = await run("full", **creds)
        await lib.job
        scope = start["scope"]
        assert (await run("list"))["tasks"][0]["status"] == "完成"
        await run("probe", ids=["1"], scope=scope, **creds)
        await lib.job
        data = await run("list")
        assert data["tasks"][0]["bytes"] == 65536
        assert data["total"] == 1
        values = (await run("detail", tid=1, scope=scope))["values"]
        assert values["原曲"]["artist"] == "歌手"
        assert values["资源"]["网关 getLyricsBySongId"] == "不支持"
        assert values["资源"]["直连 getCoverArt"] == "可用"
        assert values["资源"]["直连 getLyrics"] == "缺少引用"
        assert b"private-password" not in lib.catalog.path.read_bytes()
        assert b"test.mp3" not in lib.catalog.path.read_bytes()
        await run("incremental", **creds)
        await run("pause")
        await run("cancel")
        await asyncio.wait_for(lib.job, 2)
        assert (await run("list"))["tasks"][0]["status"] == "已取消"

    asyncio.run(go())


def test_bad_library_does_not_block_playback(rt, monkeypatch):
    rt.cfg.log_titles = True
    rt.library.catalog.path.write_bytes(b"corrupt")

    async def resolve(*args, **kwargs):
        return "https://example.invalid/redirect"

    async def validate(*args):
        pass

    monkeypatch.setattr(library.cloud, "validate", validate)

    def upstream(req):
        return httpx.Response(
            200,
            json={
                "subsonic-response": {
                    "status": "ok",
                    "song": {"id": "1", "path": "/mount/x.mp3", "size": 100},
                }
            },
        )

    async def go():
        worker = asyncio.create_task(rt.library.consume())
        app = gateway.create_app(rt.cfg, httpx.MockTransport(upstream), resolve, rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as c:
            r = await c.get(
                "/rest/stream",
                params={"u": "u", "s": "s", "t": "t", "v": "v", "c": "c", "id": "1"},
            )
            assert r.status_code == 302 and not r.content
            await rt.library.queue.join()
            assert rt.library.dropped == 1
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(go())


def test_migration_and_recheck(rt):
    import sqlite3
    from contextlib import closing

    cat = rt.library.catalog
    with closing(sqlite3.connect(cat.path)) as db, db:
        db.executescript(catalog.SCHEMA)
        db.execute("INSERT INTO tracks(scope,sid,summary) VALUES('a','1','{}')")
        db.execute("INSERT INTO observations VALUES(1,'原曲','{}',1)")
        db.execute("INSERT INTO tasks(scope,status) VALUES('a','运行中')")
    data = cat.run(cat.overview, "a", "", "", False, 0)
    assert data["version"] == 11 and data["tasks"][0]["status"] == "中断"
    assert cat.run(catalog.report, "a")["原曲"]["title"] == [1, 1, 0]
    asyncio.run(rt.library._invalidate("a", "1", "原曲"))
    assert cat.run(catalog.report, "a") == {}
    cat.run(catalog._put, "a", "1", "原曲", {"title": "重试"})
    assert cat.run(catalog.report, "a")["原曲"]["title"] == [1, 0, 0]


def test_passive_and_privacy(rt):
    lib = rt.library
    data = b'<subsonic-response status="ok"><song id="1" title="one" /></subsonic-response>'
    lib.offer(rt.cfg, "user", "getSong", data)
    assert lib.queue.empty()
    rt.cfg.log_titles = True

    async def go():
        worker = asyncio.create_task(lib.consume())
        for user in ("a", "b"):
            lib.offer(rt.cfg, user, "getSong", data)
        await lib.queue.join()
        rows = await lib.execute(library.Command(action="list"))
        assert len(rows["scopes"]) == 2 and rows["total"] == 1
        assert rows["rows"][0]["summary"]["title"] == "one"
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(go())


def test_rescan_invalid_id_and_repeat(rt, monkeypatch):
    lib = rt.library

    async def query(client, auth, route, **args):
        if route == "search3":
            return {
                "searchResult3": {
                    "song": []
                    if args["songOffset"]
                    else [{"id": "new", "title": "合辑"}]
                }
            }
        raise Failure(422, "song_missing")

    monkeypatch.setattr(library, "_request", query)

    async def go():
        scope = library._scope(rt.cfg, "u")
        await lib.db(catalog._put, scope, "old", "getSong", {"title": "合辑"})
        await lib.execute(library.Command(action="full", user="u", password="p"))
        await lib.job
        data = await lib.execute(library.Command(action="list", review=True))
        assert {r["sid"] for r in data["rows"]} == {"new", "old"}
        assert data["tasks"][0]["status"] == "部分失败"
        assert await lib.db(catalog.report, scope) == {}

    asyncio.run(go())


def test_real_http_resource_categories():
    def handle(req):
        if "Cover" in req.url.path:
            return httpx.Response(200, content=b"bad image")
        if "BySong" in req.url.path:
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={"subsonic-response": {"status": "ok", "lyrics": {"value": "test"}}},
        )

    async def go():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handle), base_url="http://example.invalid"
        ) as c:
            data = await library._resources(
                c,
                {},
                {"id": "song", "title": "title", "artist": "artist", "coverArt": "a"},
            )
            assert data == {
                "getCoverArt": "无效图片",
                "getLyricsBySongId": "不支持",
                "getLyrics": "纯文本",
            }

    asyncio.run(go())


def test_bounded_mp3_and_corrupt_input():
    frames = (bytes.fromhex("fffb9000") + bytes(413)) * 600
    with ranged(frames) as c:
        stream = tags.Ranges(
            c, "https://example.invalid", len(frames), [0], time.monotonic() + 5
        )
        assert int(tags.parse(stream, "mp3")["duration"]) == 16
    with pytest.raises(Failure):
        tags.parse(io.BytesIO(bytes(200000)), "mp3")


def test_scan_repeated_page(rt, monkeypatch):
    async def repeat(*args, **kwargs):
        return {"searchResult3": {"song": [{"id": "1"}]}}

    monkeypatch.setattr(library, "_request", repeat)

    async def go():
        rt.library.cancelled = False
        rt.library.gate.set()
        with pytest.raises(Failure) as exc:
            async for _ in rt.library._scan(rt.cfg, "a", "full", None, {}):
                pass
        assert exc.value.code == "repeated_page"

    asyncio.run(asyncio.wait_for(go(), 3))


def test_range_budget_and_timeout():
    with ranged(bytes(300000)) as c:
        reader = tags.Ranges(
            c, "https://example.invalid", 300000, [0], time.monotonic() + 5
        )
        with pytest.raises(Failure):
            reader.read(300000)
        reader.deadline = 0
        with pytest.raises(TimeoutError):
            reader.read(1)
