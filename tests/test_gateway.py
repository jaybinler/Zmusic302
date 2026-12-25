import asyncio
import logging
import socket

import httpx
import pytest
from fastapi.testclient import TestClient

from zmusic import cloud
from zmusic.gateway import create_app
from zmusic.settings import Failure, Settings, load

QUERY = dict(id="song", u="user", s="salt", t="secret", c="android", v="1.16.1")
HOST = "cdn.example.org"
URL = "https://" + HOST + "/music?sig=hidden"
SONG = dict(id="song", path="/mount/示例歌手/示例.曲目.mp3", size=12345678)


@pytest.fixture()
def cfg():
    config = load("config.example.yaml")
    config.playback.cdn_hosts = [HOST]
    config.mappings[0].mount_115_dir = "/mount"
    return config


@pytest.fixture()
def env(cfg, monkeypatch):
    calls = []
    result = {"status": "ok", "song": SONG.copy()}

    def upstream(req):
        calls.append(req.url.path)
        assert "range" not in req.headers
        if req.url.path == "/rest/getSong.view":
            assert not {"format", "maxBitRate", "timeOffset"}.intersection(req.url.params)
        return httpx.Response(200, json={"subsonic-response": result})

    async def resolver(settings, path, size, ua):
        calls.append((path, size, ua))
        return URL

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("8.8.8.8", 443))])
    client = TestClient(create_app(cfg, httpx.MockTransport(upstream), resolver),
                        follow_redirects=False, headers={"User-Agent": "Player"})
    return client, calls, result


@pytest.mark.parametrize("route", ["stream", "stream.view", "download", "download.view"])
@pytest.mark.parametrize("method,headers", [("GET", {}), ("GET", {"Range": "bytes=0-1023"}), ("HEAD", {})])
def test_first(env, route, method, headers, caplog):
    client, calls, _ = env
    with caplog.at_level(logging.INFO, logger="zmusic"):
        r = client.request(method, "/rest/" + route, params=QUERY, headers=headers)
    assert (r.status_code, r.content, r.headers["location"]) == (302, b"", URL)
    assert r.headers["cache-control"] == "private, no-store"
    assert calls == ["/rest/getSong.view", (("音乐", "示例歌手", "示例.曲目.mp3"), 12345678, "Player")]
    assert "secret" not in caplog.text and "hidden" not in caplog.text


@pytest.mark.parametrize("route", ["stream", "stream.view"])
@pytest.mark.parametrize("prefs", [
    {"format": "mp3"}, {"maxBitRate": "192"},
    {"format": "mp3", "maxBitRate": "192", "timeOffset": "0"},
    {"format": "aac", "maxBitRate": "192"},
])
def test_mobile_original_redirect(env, route, prefs):
    client, calls, _ = env
    r = client.get("/rest/" + route, params=QUERY | prefs, headers={"Range": "bytes=1024-"})
    assert (r.status_code, r.content, r.headers["location"]) == (302, b"", URL)
    assert calls == ["/rest/getSong.view", (("音乐", "示例歌手", "示例.曲目.mp3"), 12345678, "Player")]


@pytest.mark.parametrize("change,status", [({"id": ""}, 400), ({"s": "", "maxBitRate": "192"}, 401),
                                            ({"timeOffset": "30"}, 400)])
def test_early_reject(env, change, status):
    client, calls, _ = env
    assert client.get("/rest/stream", params=QUERY | change).status_code == status
    assert not calls


@pytest.mark.parametrize("password", ["测试+&%=? #", "enc:70617373"])
@pytest.mark.parametrize("route", ["stream", "stream.view", "download", "download.view"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_password_media(env, route, method, password):
    client, calls, _ = env
    query = {"id": "song", "u": "user", "v": "1.16.1", "c": "LMPlayer", "p": password}
    response = client.request(
        method, "/rest/" + route, params=query, headers={"Range": "bytes=1-"}
    )
    assert response.status_code == 302 and response.headers["location"] == URL
    assert calls[0] == "/rest/getSong.view" and len(calls) == 2


@pytest.mark.parametrize("fields,status", [
    ({"p": ""}, 401), ({"p": "enc:"}, 400), ({"p": "enc:123"}, 400),
    ({"p": "enc:XX"}, 400), ({"p": "a", "t": "b", "s": "c"}, 400),
    ({"p": "a", "apiKey": "key"}, 400), ({"p": ["a", "b"]}, 400),
    ({"p": "a", "u": ""}, 401), ({"p": "a", "c": ""}, 401),
    ({"p": "a", "v": ""}, 401),
])
def test_bad_media_credentials(env, fields, status):
    client, calls, _ = env
    params = {"id": "song", "u": "user", "c": "android", "v": "1.16.1"} | fields
    assert client.get("/rest/stream", params=params).status_code == status
    assert not calls


@pytest.mark.parametrize("route", ["getVideos", "getVideos.view"])
def test_video_list_only(env, route):
    client, calls, _ = env
    assert client.get("/rest/" + route, params=QUERY).status_code == 200
    assert calls == ["/rest/" + route]


def test_business_error(env):
    client, calls, result = env
    result.update(status="failed", error={"code": 40})
    assert client.get("/rest/ping.view", params=QUERY).status_code == 200
    assert client.get("/rest/stream", params=QUERY).status_code == 401
    assert calls == ["/rest/ping.view", "/rest/getSong.view"]


@pytest.mark.parametrize("song,status", [({"path": "/other/a"}, 403), ({"size": None}, 409),
                                           ({"id": "changed"}, 409)])
def test_song(env, song, status):
    client, calls, result = env
    result["song"].update(song)
    assert client.get("/rest/stream", params=QUERY).status_code == status
    assert calls == ["/rest/getSong.view"]


def test_wildcard_redirect(env, cfg):
    client, _, _ = env
    cfg.playback.cdn_hosts = ["*.example.org"]
    response = client.get("/rest/stream", params=QUERY)
    assert response.status_code == 302 and response.headers["location"] == URL
    cfg.playback.cdn_hosts = ["*.other.example.org"]
    assert client.get("/rest/stream", params=QUERY).status_code != 302


def test_routes(env):
    client, calls, _ = env
    assert client.post("/rest/stream", data=QUERY).status_code == 405
    assert client.get("/rest/video").status_code == 404
    assert client.get("/rest/stream?id=a&id=b").status_code == 400
    assert not calls


@pytest.mark.parametrize("status,mime", [(200, "audio/mpeg"), (206, "application/json"),
                                         (302, "text/html"), (200, "image/jpeg"), (200, "text/xml")])
def test_block(cfg, status, mime):
    def bad(req):
        return httpx.Response(status, headers={"Content-Type": mime}, content=b"ID3SECRET")
    r = TestClient(create_app(cfg, httpx.MockTransport(bad))).get("/rest/getCoverArt")
    assert r.status_code == 502 and b"ID3SECRET" not in r.content


def test_timeout(cfg):
    def timeout(req):
        raise httpx.ReadTimeout("secret")
    r = TestClient(create_app(cfg, httpx.MockTransport(timeout))).get("/rest/stream", params=QUERY)
    assert r.status_code == 504 and b"secret" not in r.content


@pytest.mark.parametrize("url", ["http://cdn.example.org/song", "https://cdn.example.org.evil.org/",
                                 "https://127.0.0.1/", "https://a@cdn.example.org/", URL + "\r\n"])
def test_target(url):
    with pytest.raises(Failure):
        asyncio.run(cloud.validate(url, [HOST]))


def test_private(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("10.0.0.1", 443))])
    with pytest.raises(Failure):
        asyncio.run(cloud.validate(URL, [HOST]))


def test_config(cfg):
    m = cfg.mappings[0]
    m.local_enabled = True
    m.nas_local_dir = "/Music"
    cfg.mappings.append(m.model_copy(update={"mount_115_dir": "/mount/sub",
                                            "remote_115_dir": "/other", "local_enabled": False}))
    assert cfg.remote("/mount/sub/A 1.梦.mp3") == ("other", "A 1.梦.mp3")
    assert cfg.remote("/Music/a") == ("音乐", "a")
    for value in ("/Music2/a", "/Music/../a", "/Music//a", "/Music/.", "/Music/a\\x", "/Music/\x00"):
        with pytest.raises(Failure):
            cfg.remote(value)
    m.local_enabled = False
    with pytest.raises(Failure):
        cfg.remote("/Music/a")
    m.mount_115_dir = "/mount/sub"
    with pytest.raises(ValueError):
        Settings.model_validate(cfg.model_dump())


@pytest.mark.parametrize("key", ["allow_nas_proxy", "allow_transcode"])
def test_policy(cfg, key):
    setattr(cfg.playback, key, True)
    with pytest.raises(ValueError):
        Settings.model_validate(cfg.model_dump())
