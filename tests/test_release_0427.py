"""隔离资料库与模拟上游，不访问真实音乐服务。"""

import io
import json
import time
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_release_0425 import ART, OTHER

from zmusic import catalog, enrichment, online, overlay_lyrics, overlay_store
from zmusic.gateway import create_app
from zmusic.library import Library, _identity, _scope
from zmusic.settings import load

AUTH = {"u": "first", "p": "test", "v": "1.16.1", "c": "player", "f": "json"}
SONG = {
    "id": "one",
    "path": "/music/test.flac",
    "size": 123,
    "artist": "测试",
    "title": "样本",
    "albumId": "x",
    "album": "专辑",
}
TEXT = "[offset:-20]\n[00:01.23][00:03.456]甲 & 乙\n[00:04]尾行"


def _write(db, scope, sid, fields, decision="确认"):
    snap = enrichment.snapshot(db, scope, sid)
    cmd = online.Request(
        action="save",
        scope=scope,
        sid=sid,
        fields=list(fields),
        version=snap["version"],
    )
    return enrichment.commit(
        db, cmd, {"source": "qq", "id": "r", "blocked": {}, **fields}, decision
    )


@pytest.fixture()
def env(tmp_path):
    cfg = load("config.example.yaml")
    cfg.log_titles = True
    runtime = SimpleNamespace(
        cfg=cfg,
        store=SimpleNamespace(path=tmp_path / "main.db", record=lambda *a: None),
    )
    library = runtime.library = Library(runtime)
    c = library.catalog
    scope = _scope(cfg, "first")
    c.run(catalog._put, scope, "one", "getSong", SONG, _identity(SONG))
    c.run(
        _write,
        scope,
        "one",
        {
            "coverArt": ART,
            "lyrics": TEXT,
            "year": "2006",
            "track": "3/10",
            "albumArtist": "测试",
        },
    )
    payload = {
        "getSong": {"song": SONG.copy()},
        "getLyricsBySongId": {"lyricsList": {"structuredLyrics": []}},
        "getLyrics": {"lyrics": {}},
    }

    def upstream(req):
        name = req.url.path.split("/")[-1].split(".")[0]
        if req.url.params.get("p") == "wrong":
            return httpx.Response(401)
        body = payload.get(name, {})
        if isinstance(body, bytes):
            assert req.url.params["id"] == "remote"
            return httpx.Response(
                200, content=body, headers={"content-type": "image/jpeg"}
            )
        if isinstance(body, int):
            return httpx.Response(body)
        if isinstance(body, str):
            return httpx.Response(
                200, content=body, headers={"content-type": "application/xml"}
            )
        return httpx.Response(
            200,
            json={"subsonic-response": {"status": "ok", "version": "1.16.1", **body}},
        )

    client = TestClient(create_app(cfg, httpx.MockTransport(upstream), runtime=runtime))

    def get(name="getSong", **kw):
        return client.get("/rest/" + name + ".view", params={**AUTH, "id": "one", **kw})

    return c, scope, payload, get, library


def _song(get, **kw):
    return get(**kw).json()["subsonic-response"]["song"]


def test_version_and_auth(env):
    c, scope, data, get, library = env
    s = _song(get)
    assert s["year"] == 2006 and s["track"] == 3 and s["size"] == 123
    assert (
        "coverArt"
        not in json.loads(library.queue.get_nowait()[-1])["subsonic-response"]["song"]
    )
    art = s["coverArt"]
    assert art.startswith("zm1-")
    r = get("getCoverArt", id=art, size="60")
    assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).size == (60, 60)
    assert _song(get, u="other") == SONG
    assert get("getCoverArt", u="other", id=art).status_code == 404
    assert get("getCoverArt", p="wrong", id=art).status_code == 401
    data["getSong"]["song"]["size"] = 999
    assert get("getCoverArt", id=art).status_code == 404
    assert "coverArt" not in _song(get)
    data["getSong"]["song"]["size"] = 123
    c.run(_write, scope, "one", {"coverArt": OTHER})
    assert get("getCoverArt", id=art).status_code == 404
    assert _song(get)["coverArt"] != art
    c.run(_write, scope, "one", {"coverArt": None}, "撤销")
    assert _song(get)["coverArt"] == art


@pytest.mark.parametrize(
    "route,container,key",
    [
        ("search", "searchResult", "match"),
        ("search2", "searchResult2", "song"),
        ("search3", "searchResult3", "song"),
        ("getPlaylist", "playlist", "entry"),
        ("getPlayQueue", "playQueue", "entry"),
        ("getStarred", "starred", "song"),
        ("getStarred2", "starred2", "song"),
        ("getSongsByGenre", "songsByGenre", "song"),
        ("getRandomSongs", "randomSongs", "song"),
        ("getSimilarSongs", "similarSongs", "song"),
        ("getSimilarSongs2", "similarSongs2", "song"),
        ("getTopSongs", "topSongs", "song"),
        ("getMusicDirectory", "directory", "child"),
        ("getAlbum", "album", "song"),
    ],
)
def test_lists(env, route, container, key):
    _, _, data, get, _ = env
    data[route] = {
        container: {"id": "x", key: [SONG, {"id": "two"}, {"id": "one", "isDir": True}]}
    }
    result = get(route, id="x").json()["subsonic-response"][container]
    assert (
        result[key][0]["track"] == 3
        and result[key][1:] == data[route][container][key][1:]
    )
    if route == "getAlbum":
        assert result["coverArt"] == result[key][0]["coverArt"]


def test_xml(env):
    _, _, data, get, _ = env
    data["search3"] = (
        '<subsonic-response xmlns="http://subsonic.org/restapi" status="ok"><searchResult3><song id="one" title="样本"/></searchResult3></subsonic-response>'
    )
    root = ET.fromstring(get("search3", f="xml").content)
    assert root.find(".//{*}song").get("year") == "2006"
    data["getLyricsBySongId"] = (
        '<subsonic-response xmlns="http://subsonic.org/restapi" status="ok"><lyricsList/></subsonic-response>'
    )
    root = ET.fromstring(get("getLyricsBySongId", f="xml").content)
    assert root.find(".//{*}line").text == "甲 & 乙"


def test_lyrics(env):
    c, scope, data, get, _ = env
    result = get("getLyricsBySongId").json()["subsonic-response"]["lyricsList"][
        "structuredLyrics"
    ][0]
    assert result["offset"] == -20 and [x["start"] for x in result["line"]] == [
        1230,
        3456,
        4000,
    ]

    def legacy():
        return get("getLyrics", artist="测试", title="样本").json()[
            "subsonic-response"
        ]["lyrics"]

    assert legacy()["value"].endswith("尾行")
    c.run(catalog._put, scope, "two", "getSong", SONG, "second")
    assert legacy() == {}
    data["getSong"] = {"status": "failed", "error": {"code": 40}}
    assert (
        get("getLyricsBySongId").json()["subsonic-response"]["lyricsList"][
            "structuredLyrics"
        ]
        == []
    )
    assert get("getSong").json()["subsonic-response"]["status"] == "failed"
    assert overlay_lyrics.parse("示例")["synced"] is False


def test_extension_and_missing_endpoint(env):
    _, _, data, get, _ = env
    data["getOpenSubsonicExtensions"] = 404
    assert get("getOpenSubsonicExtensions").json()["subsonic-response"][
        "openSubsonicExtensions"
    ] == [{"name": "songLyrics", "versions": [1]}]
    data["getLyricsBySongId"] = 404
    assert get("getLyricsBySongId").json()["subsonic-response"]["lyricsList"][
        "structuredLyrics"
    ]
    data["getLyricsBySongId"] = 403
    assert get("getLyricsBySongId").status_code == 401


def test_disable_restore_and_failure(env):
    c, scope, _, get, library = env
    art = _song(get)["coverArt"]
    c.run(
        overlay_store.settings,
        overlay_store.Preferences(
            action="save",
            scope=scope,
            flags={**overlay_store.DEFAULT, "enabled": False},
        ),
    )
    assert _song(get) == SONG
    assert get("getCoverArt", id=art).status_code == 404
    library.restoring = True
    assert _song(get) == SONG
    library.restoring = False
    c.path.write_bytes(b"invalid")
    assert _song(get) == SONG


def test_batch_latency(env):
    c, scope, data, get, _ = env
    items = [{**SONG, "id": str(i)} for i in range(500)]

    def seed(db):
        for item in items:
            catalog._put(db, scope, item["id"], "getSong", item, _identity(item))
        db.execute("INSERT INTO field_locks SELECT id,'year','1999' FROM tracks")

    c.run(seed)
    data["search3"] = {"searchResult3": {"song": items}}
    start = time.perf_counter()
    songs = get("search3").json()["subsonic-response"]["searchResult3"]["song"]
    print("500 songs ms", round(1000 * (time.perf_counter() - start), 1))
    assert len(songs) == 500 and all(v["year"] == 1999 for v in songs)


def test_current_correction_and_lock(env):
    c, scope, data, get, _ = env

    def seed(db):
        db.execute(
            "INSERT INTO correction_runs(scope,version,signature,stamp,active) VALUES(?,'v','r',1,1)",
            (scope,),
        )
        db.execute(
            """INSERT INTO corrections(scope,sid,source,field,signature,version,original,target,candidate,reason,confidence,stamp,evidence_hash)
        VALUES(?,'one','原曲','title','c','v','','样本','更正曲名','测试','高',1,'hash')""",
            (scope,),
        )
        db.execute("INSERT INTO run_items(run,signature) VALUES(1,'c')")

    c.run(seed)
    assert _song(get)["title"] == "更正曲名"
    assert (
        get("getLyrics", artist="测试", title="更正曲名")
        .json()["subsonic-response"]["lyrics"]["value"]
        .endswith("尾行")
    )
    c.run(
        catalog._put,
        scope,
        "one",
        "getSong",
        {**SONG, "title": "新名称"},
        _identity(SONG),
    )
    assert _song(get)["title"] == "样本"

    def lock(db):
        db.execute("INSERT INTO field_locks SELECT id,'title','指定曲名' FROM tracks")
        db.execute(
            "INSERT INTO field_locks SELECT id,'coverArt','已有封面' FROM tracks"
        )

    c.run(lock)
    assert _song(get)["title"] == "指定曲名" and "coverArt" not in _song(get)
    data["getSong"]["song"]["size"] = 124
    assert "year" not in _song(get)


def test_unsupported_and_forbidden(env):
    _, _, data, get, _ = env
    for code in [20, 30, 70, 40, 50]:
        data["getLyricsBySongId"] = {"status": "failed", "error": {"code": code}}
        res = get("getLyricsBySongId").json()["subsonic-response"]
        assert ("lyricsList" in res) == (code in [20, 30, 70])


def test_album_and_field_switches(env):
    c, scope, data, get, _ = env
    data["getAlbumList"] = {
        "albumList": {"album": [{"id": "x", "title": "专辑", "isDir": True}]}
    }

    def album():
        return get("getAlbumList").json()["subsonic-response"]["albumList"]["album"][0]

    assert album()["coverArt"] == _song(get)["coverArt"]
    c.run(
        overlay_store.settings,
        overlay_store.Preferences(
            action="save",
            scope=scope,
            flags={
                **overlay_store.DEFAULT,
                "coverArt": False,
                "year": False,
                "lyrics": False,
            },
        ),
    )
    assert "year" not in _song(get) and "coverArt" not in album()
    assert _song(get)["track"] == 3
    assert (
        get("getOpenSubsonicExtensions")
        .json()["subsonic-response"]
        .get("openSubsonicExtensions")
        is None
    )


def test_embedded_fallback(env):
    c, scope, data, get, _ = env
    song = {**SONG, "id": "two"}
    c.run(catalog._put, scope, "two", "getSong", song, _identity(song))
    c.run(catalog._put, scope, "two", "原曲", {"preview": ART, "lyrics": "本地示例"})
    data["getSong"] = {"song": song}
    key = _song(get, id="two")["coverArt"]
    assert get("getCoverArt", id=key).status_code == 200
    assert (
        get("getLyricsBySongId", id="two").json()["subsonic-response"]["lyricsList"][
            "structuredLyrics"
        ][0]["line"][0]["value"]
        == "本地示例"
    )
    song["coverArt"] = "original"
    assert _song(get, id="two")["coverArt"] == "original"
