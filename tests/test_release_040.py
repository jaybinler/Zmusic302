"""单曲在线补全验收。所有端点均使用本机合成样本，无真实凭据。"""

import asyncio
import io
import json
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from zmusic import catalog, enrichment, matching, online, providers
from zmusic.settings import Failure

BASE = {
    "title": "同名",
    "artist": "甲 / 乙",
    "album": "第一张",
    "duration": "198",
    "discNumber": "1",
}
RELEASE = "b94f4cd9-3aab-4cd9-b8be-13a23c7c6319"
LRC = "[00:01.00]第一行\n[01:30.02]第二行"
MATCH = dict(BASE, artist="乙、甲", source="lrc", id="123", lyrics=LRC, synced=True)


@pytest.fixture
def lib(tmp_path):
    c = catalog.Catalog(tmp_path)
    for scope in ("a", "b"):
        for source, value in (
            ("getSong", dict(BASE, path="/secret/path", size=123)),
            ("原曲", BASE),
            ("资源", {"直连 getCoverArt": "无资源", "内嵌歌词": "无资源"}),
        ):
            c.run(catalog._put, scope, "one", source, value)

    async def db(fn, *args):
        return c.run(fn, *args)

    return SimpleNamespace(db=db, restoring=False, c=c)


def test_version_calibration():
    local = dict(BASE, missing=["lyrics"], manual=[])
    variants = [
        {},
        {"title": "同名 (Live)"},
        {"artist": "另一位"},
        {"title": "同名（翻唱）"},
        {"album": "第一张 Remastered"},
        {"discNumber": "2"},
        {"duration": "160"},
    ]
    judged = [matching.assess(local, {**MATCH, **change}) for change in variants]
    assert [matching.automatic(local, [r]) for r in judged] == [["lyrics"]] + [[]] * 6
    assert not matching.automatic(local, judged[:1] * 2)
    assert not matching.automatic(local, [])
    assert not matching.automatic(dict(local, manual=["lyrics"]), judged[:1])
    assert judged[0]["score"] == 100 and not judged[0]["blocked"]


@pytest.mark.parametrize(
    "bad",
    [
        "[00:60]bad",
        "[05:00]late",
        "[00:10]one\n[00:09]two",
        "[00:01]",
        "no timestamps",
        "[offset:1000]\n[00:01]x",
    ],
)
def test_invalid_lyrics(bad):
    row = matching.assess(BASE, {**MATCH, "lyrics": bad})
    assert "lyrics" in row["blocked"]


def test_plain_duplicate():
    local = dict(BASE, lyrics=LRC)
    for row in (MATCH, dict(MATCH, lyrics="text", synced=False)):
        assert matching.assess(local, row)["blocked"]["lyrics"]
    assert (
        matching.assess(BASE, dict(MATCH, lyrics="text", synced=False))["lyricType"]
        == "纯文本"
    )


def test_lifecycle(lib, tmp_path, monkeypatch):
    api = online.Online(lib)
    seen = []

    async def fake(src, q, timeout):
        seen.append((src, q))
        if src == "caa":
            assert q == RELEASE
            img = io.BytesIO()
            Image.new("RGB", (5, 7)).save(img, "PNG")
            return [providers._image(img.getvalue())]
        if src == "mb":
            return [
                dict(
                    BASE,
                    source="mb",
                    release=RELEASE,
                    id="rec",
                    year="2000",
                    date="2000-05",
                )
            ]
        return [MATCH.copy()]

    monkeypatch.setattr(providers, "fetch", fake)

    async def run(action, version="", **kwargs):
        return await api.execute(
            online.Request(
                action=action, scope="a", sid="one", version=version, **kwargs
            )
        )

    async def flow():
        s = await run("detail")
        v = s["version"]
        assert "secret" not in str(s)
        with pytest.raises(Failure, match="source_disabled"):
            await run("search", v)
        assert not seen
        view = await run("configure", source="lrc", enabled=True)
        assert view["stats"]["priority"] == 1
        found = await run("search", v, auto=True)
        assert found["adopted"] == ["lyrics"]
        assert seen == [("lrc", "同名 甲 / 乙")]
        s = found["state"]
        assert s["local"]["lyrics"] == LRC
        assert lib.c.run(enrichment.snapshot, "b", "one")["local"]["lyrics"] == ""
        with pytest.raises(Failure, match="selection_changed"):
            await run("undo", v, fields=["lyrics"])
        await run("configure", source="lrc", enabled=False)
        await run("configure", source="mb", enabled=True)
        await run("configure", source="caa", enabled=True)
        v = s["version"]
        found = await run("search", v)
        token = found["token"]
        row = await run("cover", v, token=token)
        assert "5 × 7" in row["image"]
        with pytest.raises(Failure, match="invalid_input"):
            await run("save", v, token=token, fields=["coverArt", "bad"])
        assert (await run("detail"))["version"] == v
        applied = await run("save", v, token=token, fields=["coverArt", "year"])
        assert applied["local"]["year"] == "2000"
        assert "track" not in applied["current"]
        assert (await run("overview"))["stats"]["priority"] == 0
        again = catalog.Catalog(tmp_path).run(enrichment.snapshot, "a", "one")
        assert again["local"]["coverArt"].startswith("data:image/png;")
        assert again["events"][0]["evidence"]["release"] == RELEASE
        assert again["events"][0]["evidence"]["date"] == "2000-05"
        undone = await run("undo", again["version"], fields=["coverArt", "lyrics"])
        assert undone["current"].keys() == {"year"}
        assert (await run("overview"))["stats"]["priority"] == 1
        assert undone["local"].get("lyrics") == ""
        assert (
            lib.c.run(
                lambda db: db.execute(
                    "SELECT COUNT(*) FROM online_resources"
                ).fetchone()[0]
            )
            == 2
        )

    asyncio.run(flow())


@pytest.mark.parametrize(
    "status,expected",
    [
        (401, "source_credentials"),
        (429, "source_rate"),
        (503, "source_unavailable"),
        (500, "upstream_error"),
        (302, "invalid_target"),
        (200, "invalid_cover"),
        (408, "timeout"),
    ],
)
def test_network_boundaries(status, expected, monkeypatch):
    client = httpx.AsyncClient

    def respond(request):
        if status == 408:
            raise httpx.ReadTimeout("sensitive")
        return httpx.Response(
            status,
            headers={"location": "https://localhost/private?token=secret"},
            content=b"bad",
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    with pytest.raises(Failure, match=expected) as err:
        asyncio.run(providers.fetch("caa", RELEASE, 2))
    assert "secret" not in str(err.value)


def test_tencent_contract(tmp_path, monkeypatch):
    key = tmp_path / "key.json"
    key.write_text(
        json.dumps(
            {
                "SecretId": "testid",
                "SecretKey": "private-key",
                "UserId": "fixture",
                "AppName": "example",
            }
        )
    )
    monkeypatch.setattr(providers, "KEY_FILE", key)
    client = httpx.AsyncClient

    def respond(request):
        assert request.headers["x-tc-action"] == "SearchKTVMusics"
        assert request.headers["Authorization"].startswith("TC3-HMAC-SHA256")
        assert json.loads(request.content)["KeyWord"] == "同名"
        return httpx.Response(
            200,
            json={
                "Response": {
                    "KTVMusicInfoSet": [
                        {
                            "MusicId": "a",
                            "Name": "同名",
                            "Duration": 198000,
                            "SingerSet": ["甲"],
                            "AlbumInfo": {
                                "Name": "专辑",
                                "CoverInfoSet": [{"Url": "https://private"}],
                            },
                        }
                    ]
                }
            },
        )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    result = asyncio.run(providers.fetch("tencent", "同名", 3))
    assert result[0]["duration"] == "198" and "private" not in str(result)


def test_rollback_v6(lib, tmp_path):
    with sqlite3.connect(lib.c.path) as db:
        db.executescript(
            "DROP TABLE online_current;DROP TABLE online_events;DROP TABLE online_resources;DROP TABLE online_sources;PRAGMA user_version=6;"
        )
    c = catalog.Catalog(tmp_path)
    assert c.run(enrichment.snapshot, "a", "one")["local"]["title"] == "同名"
    backup = next(tmp_path.glob("library-*.bak"))
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 6
    c.run(c.maintain, "restore", backup.name)
    assert c.run(enrichment.snapshot, "a", "one")["current"] == {}


@pytest.mark.parametrize("cover,lyrics", [(True, False), (False, True), (True, True)])
def test_missing_counts_and_undo(lib, cover, lyrics):
    c = lib.c
    res = {
        "直连 getCoverArt": "无资源" if cover else "可用",
        "内嵌歌词": "无资源" if lyrics else "同步歌词",
    }
    c.run(catalog._put, "a", "one", "资源", res)
    initial = c.run(enrichment.summary, "a")
    assert initial["priority"] == 1
    fields = (["lyrics"] if lyrics else []) + (["coverArt"] if cover else [])
    cmd = online.Request(
        action="save",
        scope="a",
        sid="one",
        version=c.run(enrichment.snapshot, "a", "one")["version"],
        fields=fields,
    )
    row = dict(
        MATCH, coverArt="data:image/png;base64,test", coverSource="caa", blocked={}
    )
    state = c.run(enrichment.commit, cmd, row, "确认")
    assert c.run(enrichment.summary, "a")["priority"] == 0
    c.run(
        enrichment.commit,
        cmd.model_copy(update={"version": state["version"]}),
        {},
        "撤销",
    )
    assert c.run(enrichment.summary, "a") == initial


def test_reject_expiry_disable_and_conflict(lib, monkeypatch):
    api = online.Online(lib)
    calls = []

    async def fetch(*args):
        calls.append(args)
        return [MATCH.copy()]

    monkeypatch.setattr(providers, "fetch", fetch)

    async def run():
        async def act(action, v="", **kwargs):
            return await api.execute(
                online.Request(action=action, sid="one", scope="a", version=v, **kwargs)
            )

        await act("configure", source="lrc", enabled=True)
        first = await act("detail")
        v = first["version"]
        r = await act("search", v)
        key = r["token"]
        with pytest.raises(Failure, match="selection_changed"):
            await api.execute(
                online.Request(
                    action="save",
                    scope="b",
                    sid="one",
                    token=key,
                    fields=["lyrics"],
                    version=lib.c.run(enrichment.snapshot, "b", "one")["version"],
                )
            )
        api.cache[key] = (0, *api.cache[key][1:])
        with pytest.raises(Failure, match="selection_changed"):
            await act("save", v, token=key, fields=["lyrics"])
        api.last.clear()
        r = await act("search", v)
        rejected = await act("reject", v, token=r["token"], fields=["lyrics"])
        assert not rejected["current"] and "lyrics" in rejected["local"]["manual"]
        api.last.clear()
        r = await act("search", rejected["version"], auto=True)
        assert not r["adopted"]
        lib.c.run(catalog._put, "a", "one", "getSong", dict(BASE, artist="其他歌手"))
        with pytest.raises(Failure, match="selection_changed"):
            await act("save", rejected["version"], token=r["token"], fields=["lyrics"])
        await act("configure", source="lrc", enabled=False)
        with pytest.raises(Failure, match="source_disabled"):
            await act("test", source="lrc")
        assert len(calls) == 3

    asyncio.run(run())


def test_basic_missing_and_restore_previous(lib):
    c = lib.c
    for source in ("getSong", "原曲"):
        c.run(catalog._put, "a", "one", source, {"title": "同名", "duration": "198"})
    first = c.run(enrichment.snapshot, "a", "one")
    assert {"artist", "album"} <= set(first["local"]["missing"])
    row = matching.assess(first["local"], MATCH.copy())
    assert not row["eligible"]
    cmd = online.Request(
        action="save", scope="a", sid="one", version=first["version"], fields=["artist"]
    )
    state = c.run(enrichment.commit, cmd, row, "确认")
    assert state["local"]["artist"] == MATCH["artist"] and "album" not in state["local"]
    cmd = cmd.model_copy(update={"version": state["version"]})
    second = c.run(enrichment.commit, cmd, dict(row, artist="新人"), "确认")
    restored = c.run(
        enrichment.commit,
        cmd.model_copy(update={"version": second["version"]}),
        {},
        "撤销",
    )
    assert restored["local"]["artist"] == state["local"]["artist"]
    assert restored["origins"] == state["origins"]


def test_recording_and_cover_redirect(monkeypatch):
    client = httpx.AsyncClient
    buf = io.BytesIO()
    Image.new("RGB", (20, 12)).save(buf, "JPEG")

    def respond(req):
        if req.url.host == "musicbrainz.org":
            assert req.url.params["query"] == 'recording:"同名" AND artist:"甲"'
            return httpx.Response(
                200,
                json={
                    "recordings": [
                        {
                            "id": "recording",
                            "title": "同名",
                            "artist-credit": [{"name": "甲"}],
                            "releases": [
                                {
                                    "id": RELEASE,
                                    "date": "2008",
                                    "title": "专辑",
                                    "media": [
                                        {
                                            "position": 2,
                                            "track": [
                                                {"number": "07", "length": 198000}
                                            ],
                                        }
                                    ],
                                }
                            ],
                        }
                    ]
                },
            )
        if req.url.host == "coverartarchive.org":
            return httpx.Response(
                307, headers={"Location": "https://archive.org/download/sample.jpg"}
            )
        return httpx.Response(200, content=buf.getvalue())

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    row = asyncio.run(providers.fetch("mb", ("同名", "甲"), 5))[0]
    assert row["track"] == "07" and row["discNumber"] == "2" and row["year"] == "2008"
    assert asyncio.run(providers.fetch("caa", row["release"], 5))[0][
        "image"
    ].startswith("20 × 12")
