"""v0.3.1 只在临时目录与内存中验证，不连接真实曲库。"""

import asyncio
import io
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from PIL import Image

from zmusic import catalog, companions, library
from zmusic import investigation as inv
from zmusic.settings import Failure, load


@pytest.fixture
def cat(tmp_path):
    return catalog.Catalog(tmp_path)


def evidence(values):
    return {
        "meter": [1024, 128],
        "values": values,
        "errors": {},
        "state": "成功",
        "fmt": "mp3",
    }


def test_history_and_pairing(cat):
    def seed(db):
        ids = list(map(str, range(6)))
        task = inv.prepare(db, "a", "probe", ids, {})
        for n in range(950):
            sid = str(n)
            song = {"title": "歌曲" + sid, "track": 0}
            if n >= 183:
                song["coverArt"] = "ref"
            catalog._put(db, "a", sid, "getSong", song)
            if n < 6:
                values = {"getSong": song, "原曲": {"artist": "歌手", "title": "原名"}}
                if n != 5:
                    values["search3"] = {"title": "曲名", "artist": "歌手"}
                item = evidence(values)
                if n == 5:
                    item["errors"]["search3"] = "未命中 ID"
                inv.finish(db, task, sid, item, "未命中 ID" if n == 5 else "")
                inv.finish(db, task, sid, item, "")
        return task

    tid = cat.run(seed)

    def report(**options):
        return cat.run(
            inv.analyze, library.Command(action="report", scope="a", **options)
        )

    all_rows = report()
    assert all_rows["total"] == 950
    assert all_rows["stats"]["coverArt"]["getSong"]["缺失"] == 183
    assert all_rows["stats"]["track"]["getSong"]["零值"] == 950
    assert report(ids=["1", "1", "2"])["total"] == 2
    r = report(latest=True, name="artist")
    assert r["total"] == 6 and r["tracks"] == 6 and r["conflicts"] == 6
    assert r["pairs"]["artist"]["getSong缺失"] == 5
    assert r["details"][-1]["errors"]["search3"] == "未命中 ID"
    assert report(tid=tid, sources=["search3", "getSong"])["eligible"]["artist"] == 5
    cat.run(catalog._put, "a", "1", "getSong", {"artist": "新值"})
    assert r == report(tid=tid, name="artist")
    assert cat.run(
        lambda db: db.execute("SELECT done,bytes FROM tasks").fetchone()[:]
    ) == (6, 6912)
    with pytest.raises(Failure):
        cat.run(inv.analyze, library.Command(action="report", scope="b", tid=tid))


def test_v2_backup_and_restore(cat):
    with closing(sqlite3.connect(cat.path)) as db, db:
        db.executescript(catalog.SCHEMA + catalog.MIGRATE_2)
        db.execute("INSERT INTO tracks(scope,sid,summary) VALUES('a','old','{}')")
        db.execute("INSERT INTO tasks(kind,scope) VALUES('probe','a')")
    result = cat.run(cat.overview, "a", "", "", False, 0)
    assert result["version"] == 11 and len(result["backups"]) == 1
    with pytest.raises(Failure):
        cat.run(inv.analyze, library.Command(action="report", scope="a", latest=True))
    cat.run(catalog._put, "a", "2", "getSong", {"title": "new"})
    cat.run(cat.maintain, "restore", result["backups"][0])
    assert cat.run(cat.overview, "a", "", "", False, 0)["total"] == 1


def test_resume_only_pending(cat):
    task = cat.run(inv.prepare, "a", "tags", ["1", "2"], {"local": True})
    cat.run(inv.finish, task, "1", evidence({"原曲": {"title": "完成"}}), "")
    new = catalog.Catalog(cat.path.parent)
    with pytest.raises(Failure):
        new.run(inv.restart, "b", task)
    kind, ids, options = new.run(inv.restart, "a", task)
    assert kind == "tags" and ids == ["2"] and options["local"]
    with pytest.raises(Failure):
        new.run(inv.restart, "a", task)


def test_batch_filter_and_token(cat):
    rt = SimpleNamespace(
        store=SimpleNamespace(path=cat.path), cfg=load("config.example.yaml")
    )
    lib = library.Library(rt)
    scope = library._scope(rt.cfg, "u")

    def seed(db):
        for i in range(125):
            catalog._put(db, scope, str(i), "getSong", {"title": "测试"})
            catalog._put(db, scope, str(i), "原曲", {"artist": "歌手"})

    cat.run(seed)

    async def run():
        params = {"scope": scope, "missing": "artist", "source": "getSong"}
        cmd = library.Command(action="preview", **params)
        r = await lib.execute(cmd)
        assert r["count"] == 125
        assert (await lib.execute(cmd.model_copy(update={"source": "原曲"})))[
            "count"
        ] == 0
        cat.run(catalog._put, scope, "0", "getSong", {"artist": "更新"})
        with pytest.raises(Failure) as exc:
            await lib.execute(
                library.Command(action="probe", batch=True, token=r["token"], **params)
            )
        assert exc.value.code == "selection_changed"

    asyncio.run(run())


def test_album_decisions_persist(cat):
    original = {"title": "原版", "album": "同名", "artist": "甲"}
    cat.run(catalog._put, "a", "1", "getSong", original)
    for n in ("2", "3"):
        cat.run(
            catalog._put, "a", n, "getSong", dict(original, albumId=n, discNumber=n)
        )
    cat.run(catalog._put, "b", "4", "getSong", dict(original, albumId="4"))

    def candidates():
        return cat.run(inv.albums, library.Command(action="albums", scope="a"))

    row = candidates()["items"][0]
    a, b = row["choices"]
    for key, accept in ((a, False), (b, True)):
        cat.run(
            inv.albums,
            library.Command(
                action="decide", scope="a", tid=row["id"], name=key, accept=accept
            ),
        )
    cat.run(catalog._put, "a", "1", "getSong", original)
    assert candidates()["total"] == 0
    assert cat.run(cat.overview, "a", "", "", False, 0)["stats"][2] == 2


def test_sidecars_local_and_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMUSIC_READONLY_ROOT", str(tmp_path))
    (tmp_path / "歌.LRC").write_bytes("[00:10.00]歌词".encode("gb18030"))
    (tmp_path / "cover.jpg").write_bytes(b"fake")
    Image.new("RGB", (2, 2)).save(tmp_path / "folder.png")
    before = {p: p.stat().st_mtime_ns for p in tmp_path.iterdir()}
    meter = [0, 0]
    state, data = asyncio.run(companions.inspect_files(None, ("歌.mp3",), meter, True))
    assert state["LRC"] == "同步歌词" and "歌词" in data["lyrics"]
    assert state["伴随封面"] == "可用" and "无效" in state["伴随图片明细"]
    assert meter[1] == sum(f.stat().st_size for f in before)
    assert before == {p: p.stat().st_mtime_ns for p in tmp_path.iterdir()}
    for path in [("..", "secret"), ("/etc", "passwd"), ("C:", "etc")]:
        with pytest.raises(Failure):
            companions._local(path)
    monkeypatch.delenv("ZMUSIC_READONLY_ROOT")
    with pytest.raises(Failure):
        companions._local(("test",))


def test_invalid_image():
    buf = io.BytesIO()
    Image.new("RGB", (2, 2)).save(buf, "PNG")
    assert companions.image_ok(buf.getvalue())
    assert not companions.image_ok(buf.getvalue()[:20])
    assert companions.lyric_type("文本") == "纯文本"
    assert companions.lyric_type("") == "无资源"
    with pytest.raises(Failure):
        companions.decode(b"\xff")


@pytest.mark.parametrize("ext", ["mp3", "flac", "m4a"])
def test_local_tags_and_immutability(ext, tmp_path, monkeypatch):
    from test_library import sample

    monkeypatch.setenv("ZMUSIC_READONLY_ROOT", str(tmp_path))
    data = sample(ext)
    file = tmp_path / ("test." + ext)
    file.write_bytes(data)
    stamp = file.stat().st_mtime_ns
    meter = [0, 0]
    assert companions.local_tags((file.name,), len(data), ext, meter)["title"] == "中文"
    assert 0 < meter[0] < len(data)
    assert file.stat().st_mtime_ns == stamp and file.read_bytes() == data


def test_partial_search_keeps_tag_success_and_previous(cat, monkeypatch):
    from test_library import sample

    cfg = load("config.example.yaml")
    cfg.mappings[0].mount_115_dir = "/mount"
    scope = library._scope(cfg, "tester")
    lib = library.Library(
        SimpleNamespace(store=SimpleNamespace(path=cat.path), cfg=cfg)
    )
    cat.run(catalog._put, scope, "1", "search3", {"title": "旧曲名"})
    root = cat.path.parent / "mount"
    folder = root / "音乐"
    folder.mkdir(parents=True)
    monkeypatch.setenv("ZMUSIC_READONLY_ROOT", str(root))
    data = sample("mp3")
    (folder / "a.mp3").write_bytes(data)
    (folder / "a.lrc").write_text("[01:02]测试", encoding="utf8")

    async def request(c, auth, route, **kwargs):
        if route == "search3":
            return {"searchResult3": {"song": []}}
        if route == "getSong":
            return {
                "song": {
                    "id": "1",
                    "title": "中文",
                    "path": "/mount/a.mp3",
                    "size": len(data),
                }
            }
        return {}

    monkeypatch.setattr(library, "_request", request)

    async def go():
        await lib.execute(
            library.Command(
                action="probe",
                user="tester",
                password="example",
                scope=scope,
                ids=["1"],
                local=True,
                sidecars=True,
            )
        )
        await lib.job
        row = (await lib.execute(library.Command(action="list")))["tasks"][0]
        assert row["status"] == "部分失败" and row["progress"][0]["state"] == "成功"
        detail = await lib.execute(library.Command(action="detail", scope=scope, tid=1))
        assert detail["previous"]["search3"]["title"] == "旧曲名"
        result = await lib.execute(
            library.Command(action="report", scope=scope, latest=True, name="artist")
        )
        assert result["tracks"] == 1 and result["lyrics"] == 1
        assert result["details"][0]["errors"]["直连 search3"] == "未命中 ID"
        assert "search3" not in result["stats"]["artist"]
        assert result["assets"]["LRC"]["同步歌词"] == 1

    asyncio.run(go())


def test_115_siblings_without_cookie_leak(monkeypatch):
    import httpx

    from zmusic import cloud

    cfg = load("config.example.yaml")
    cfg.playback.cdn_hosts = ["cdn.example.org"]
    content = b"[00:01]text"

    async def authorize(*args):
        return "session=fake", 123

    async def directory(*args, **kw):
        return {
            "state": True,
            "cid": 0,
            "offset": 0,
            "count": 3,
            "data": [
                {"n": "song.lrc", "fid": 1, "cid": 0, "s": len(content)},
                {"n": "other.lrc", "fid": 2, "cid": 0, "s": 20},
                {"n": "cover.jpg", "fid": 3, "cid": 0, "s": 9000000},
            ],
        }

    async def sign(drive, row, size, uid):
        assert row["fid"] == 1
        return "https://cdn.example.org/test"

    async def validate(url, hosts):
        assert hosts == ["cdn.example.org"]

    requests = []

    def fetch(req):
        requests.append(req)
        return httpx.Response(200, stream=httpx.ByteStream(content))

    original = httpx.AsyncClient
    monkeypatch.setattr(cloud, "_authorize", authorize)
    monkeypatch.setattr(cloud, "_json", directory)
    monkeypatch.setattr(cloud, "_sign", sign)
    monkeypatch.setattr(cloud, "validate", validate)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(fetch), **kw),
    )
    meter = [0, 0]
    states, values = asyncio.run(
        companions.inspect_files(cfg, ("song.mp3",), meter, False)
    )
    assert len(requests) == 1 and "cookie" not in requests[0].headers
    assert states["伴随封面"] == "无效或超限" and values["lyrics"] == content.decode()
    assert meter == [0, len(content)]


def test_resume_and_playback(cat, monkeypatch):
    from pathlib import Path

    import httpx

    from zmusic import gateway
    from zmusic.runtime import Runtime

    config = cat.path.parent / "config.yaml"
    config.write_bytes(Path("config.example.yaml").read_bytes())
    rt = Runtime(config, cat.path.parent)
    rt.cfg.mappings[0].mount_115_dir = "/mount"
    lib = rt.library = library.Library(rt)
    scope = library._scope(rt.cfg, "u")
    song = {"id": "1", "title": "现场", "path": "/mount/a.mp3", "size": 500000}
    cat.run(catalog._put, scope, "1", "getSong", song, library._identity(song))
    task = cat.run(
        inv.prepare, scope, "tags", ["1", "2"], {"local": False, "sidecars": False}
    )
    cat.run(inv.finish, task, "1", evidence({"原曲": {"title": "现场"}}), "")
    seen = []
    ready = asyncio.Event()
    release = asyncio.Event()

    async def query(*args, **kw):
        seen.append(kw["id"])
        return {"song": dict(song, id=kw["id"])}

    async def resolve(*args, **kwargs):
        if not kwargs:
            ready.set()
            await release.wait()
        return "https://cdn.example.org/test"

    async def validate(*args):
        pass

    monkeypatch.setattr(library, "_request", query)
    monkeypatch.setattr(library.cloud, "resolve", resolve)
    monkeypatch.setattr(library.cloud, "validate", validate)
    monkeypatch.setattr(library.tags, "extract", lambda *args: {"title": "测试"})

    def upstream(req):
        return httpx.Response(
            200, json={"subsonic-response": {"status": "ok", "song": song}}
        )

    async def go():
        await lib.execute(
            library.Command(
                action="restart", user="u", password="p", scope=scope, tid=task
            )
        )
        await asyncio.wait_for(ready.wait(), 3)
        app = gateway.create_app(rt.cfg, httpx.MockTransport(upstream), resolve, rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as c:
            r = await c.get(
                "/rest/stream", params={"u": "u", "s": "s", "t": "t", "v": "v", "c": "c", "id": "1"}
            )
            assert r.status_code == 302 and not r.content
        release.set()
        await lib.job
        assert seen == ["1", "2"]
        result = await lib.execute(library.Command(action="list", scope=scope))
        assert (
            result["tasks"][0]["done"] == 2 and result["tasks"][0]["status"] == "完成"
        )

    try:
        asyncio.run(go())
    finally:
        rt.store.db.close()


def test_retry_only_failed_and_count_bytes(cat, monkeypatch):
    rt = SimpleNamespace(
        store=SimpleNamespace(path=cat.path), cfg=load("config.example.yaml")
    )
    lib = library.Library(rt)
    scope = library._scope(rt.cfg, "u")
    attempted = []

    async def item(cfg, scope, kind, client, auth, sid, hit, meter):
        attempted.append(sid)
        meter[0] = 100
        if len(attempted) == 1:
            raise Failure(422, "invalid_range")

    monkeypatch.setattr(lib, "_item", item)

    async def go():
        params = {"scope": scope, "user": "u", "password": "tmp"}
        task = await lib.execute(
            library.Command(action="tags", ids=["1", "2"], **params)
        )
        await lib.job
        await lib.execute(library.Command(action="retry", tid=task["id"], **params))
        await lib.job
        assert attempted == ["1", "2", "1"]
        data = await lib.execute(library.Command(action="list", scope=scope))
        assert [t["bytes"] for t in data["tasks"]] == [100, 200]

    asyncio.run(go())


def test_synced_and_multiple_images():
    from mutagen.id3 import APIC, ID3, SYLT

    from zmusic import tags

    text = ID3()
    text.add(SYLT(encoding=3, format=2, type=1, text=[("测试", 1250)]))
    image = io.BytesIO()
    Image.new("RGB", (2, 2)).save(image, "PNG")
    text.add(APIC(mime="image/png", data=b"bad", desc="bad"))
    text.add(APIC(mime="image/png", data=image.getvalue(), desc="good"))
    buf = io.BytesIO()
    text.save(buf)
    buf.seek(0)
    result = tags.parse(buf, "mp3")
    assert result["imageCount"] == 2 and result["imageStatus"] == "可用"
    assert result["lyrics"] == "[00:01.250]测试"
