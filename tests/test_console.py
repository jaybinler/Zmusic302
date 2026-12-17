import asyncio
import json
import socket
from pathlib import Path

import httpx
import pytest
import yaml

from zmusic import cloud, gateway
from zmusic.admin import admin_app
from zmusic.runtime import Runtime
from zmusic.settings import Failure, load


class LocalClient:
    # Keep ASGI calls on the thread owning this temporary SQLite connection.
    def __init__(self, app, client=("127.0.0.1", 5000)):
        self.transport = httpx.ASGITransport(app=app, client=client)
        self.headers = {}

    async def request(self, method, path, **kwargs):
        async with httpx.AsyncClient(
            transport=self.transport, base_url=LOCAL, headers=self.headers
        ) as client:
            return await client.request(method, path, **kwargs)

    def get(self, path, **kwargs):
        return asyncio.run(self.request("GET", path, **kwargs))

    def post(self, path, **kwargs):
        return asyncio.run(self.request("POST", path, **kwargs))


LOCAL = "http://127.0.0.1:18026"


@pytest.fixture()
def rt(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_bytes(Path("config.example.yaml").read_bytes())
    state = Runtime(path, tmp_path)
    yield state
    state.store.db.close()


@pytest.fixture()
def panel(rt):
    return LocalClient(admin_app(rt))


def login(rt, panel):
    path = rt.path.parent / "bootstrap.txt"
    data = {"user": "admin", "password": "a test password", "code": path.read_text()}
    response = panel.post("/api/login", json=data)
    assert response.status_code == 200
    assert not path.exists()
    panel.headers["Authorization"] = "Bearer " + response.json()["token"]
    return data


def test_isolation(panel, rt):
    assert panel.get("/api/config").status_code == 401
    assert (
        panel.get("/api/session", headers={"host": "untrusted.example"}).status_code
        == 403
    )
    assert (
        panel.get("/api/session", headers={"x-forwarded-for": "127.0.0.1"}).status_code
        == 403
    )
    external = LocalClient(admin_app(rt), client=("8.8.8.8", 80))
    assert external.get("/api/session").status_code == 403
    data = login(rt, panel)
    assert panel.get("/rest/ping.view").status_code == 404
    assert (
        panel.post(
            "/api/logout", json={}, headers={"origin": "https://bad.invalid"}
        ).status_code
        == 403
    )
    old = panel.headers["Authorization"]
    data["change"] = "a new password"
    assert panel.post("/api/password", json=data).status_code == 200
    assert panel.get("/api/config", headers={"authorization": old}).status_code == 401
    assert "password" not in rt.path.read_text()


def test_rate_limit(panel):
    for i in range(9):
        r = panel.post(
            "/api/login", json={"user": "a", "password": "wrong", "code": "bad"}
        )
        assert r.status_code == (401 if i < 8 else 429)
        assert "wrong" not in r.text


def test_legacy(tmp_path):
    d = yaml.safe_load(Path("config.example.yaml").read_text("utf8"))
    del d["server"]["admin_port"]
    d["cache"] = {"file_id_ttl_seconds": 0, "cache_signed_urls": False}
    for p in (18025, 18026):
        d["server"]["proxy_port"] = p
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(d))
        cfg = load(path)
        assert cfg.server.proxy_port == p and cfg.server.admin_port == p + 1
        assert cfg.cache.file_id_ttl_seconds == 0


def test_atomic_config(rt, panel):
    login(rt, panel)
    before = rt.path.read_bytes()
    snap = panel.get("/api/config").json()
    cfg = snap["config"]
    cfg["server"]["admin_port"] = 18025
    assert panel.post("/api/config", json=snap).status_code == 400
    cfg["server"]["admin_port"] = 18026
    cfg["tgtodrive"]["token_file"] = "/etc/other"
    assert panel.post("/api/config", json=snap).status_code == 400
    cfg["tgtodrive"]["token_file"] = rt.cfg.tgtodrive.token_file
    cfg["tgtodrive"]["base_url"] = "https://elsewhere.invalid"
    assert panel.post("/api/config", json=snap).status_code == 400
    assert rt.path.read_bytes() == before
    cfg["tgtodrive"]["base_url"] = rt.cfg.tgtodrive.base_url
    cfg["mappings"][0]["remote_115_dir"] = "/new"
    rt.store.put("test", "dir", ["a"], 0, 1, None, 60)
    assert panel.post("/api/config", json=snap).status_code == 200
    assert rt.cfg.mappings[0].remote_115_dir == "/new"
    assert not rt.store.get("test")
    assert next(rt.path.parent.glob("backups/*")).read_bytes() == before
    assert panel.post("/api/config", json=snap).status_code == 409


def test_cache_and_expiry(rt, monkeypatch):
    calls = []

    async def find(client, parent, name, file):
        calls.append(name)
        return {"cid": "10", "n": name, "fid": "23", "pc": "fakepc", "s": 100}

    async def sign(client, row, size, uid):
        calls.append("sign")
        if row["pc"] == "expired":
            raise Failure(502, "sign_failed")
        return "https://cdn.example.org/file?sig=private"

    monkeypatch.setattr(cloud, "_find", find)
    monkeypatch.setattr(cloud, "_sign", sign)

    async def go(uid=7):
        info = {}
        await cloud._cached_sign(
            None, rt.cfg, ("music", "song"), 100, uid, rt.store, info, rt.locks
        )
        return info["hit"]

    assert asyncio.run(go()) == 0
    assert asyncio.run(go()) == 1
    assert calls == ["music", "song", "sign", "sign"]
    assert asyncio.run(go(8)) == 0
    rt.store.db.execute("UPDATE files SET pc='expired' WHERE kind='file'")
    assert asyncio.run(go()) == 0
    assert calls[-4:] == ["sign", "music", "song", "sign"]
    assert "fakepc" not in json.dumps(rt.store.files("", 0))
    rt.store.db.execute("UPDATE files SET expires=0")
    rt.store.clear("expired")
    assert rt.store.files("", 0)["total"] == 0


def test_gateway_discovery_and_privacy(rt, monkeypatch):
    def upstream(req):
        return httpx.Response(
            200,
            json={
                "subsonic-response": {
                    "status": "ok",
                    "song": {
                        "id": "demo",
                        "title": "private_title",
                        "size": 123,
                        "path": "/zspace/extdev/EXAMPLE_DISK/音乐/a.mp3",
                    },
                }
            },
        )

    async def resolve(*args, **kwargs):
        return "https://cdn.example.org/file?sig=hidden"

    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("8.8.8.8", 443))]
    )
    client = LocalClient(
        gateway.create_app(rt.cfg, httpx.MockTransport(upstream), resolve, runtime=rt)
    )
    params = dict(
        u="demo", t="private_auth", s="s", v="v", c="c", id="demo", maxBitRate="192"
    )
    assert client.get("/rest/stream", params=params).status_code == 502
    assert rt.store.stats()["hosts"][0]["host"] == "cdn.example.org"
    rt.cfg.playback.cdn_hosts.append("cdn.example.org")
    assert client.get("/rest/stream", params=params).status_code == 302
    assert rt.store.stats()["hourly"][0]["ok"] == 1
    assert set(rt.store.logs()[0]["trace"]["stages"]) == {"queue", "lookup", "cdn"}
    assert len(rt.store.logs(kind="cdn")) == 1
    audit = json.dumps(rt.store.logs())
    assert all(
        value not in audit for value in ("hidden", "private_title", "private_auth")
    )
    assert rt.store.logs(query="' OR 1=1 --") == []


def test_switch_trace(rt):
    def upstream(req):
        if req.url.path == "/rest/scrobble":
            return httpx.Response(200, json={"subsonic-response": {"status": "ok"}})
        return httpx.Response(
            200, json={"subsonic-response": {"status": "failed", "error": {"code": 70}}}
        )

    client = LocalClient(
        gateway.create_app(rt.cfg, httpx.MockTransport(upstream), runtime=rt)
    )
    params = dict(
        id="private_song",
        t="private_auth",
        u="private_name",
        v="v",
        s="salt",
        c="client",
    )
    client.headers = {"User-Agent": "Android 17 private_device", "Range": "bytes=0-"}
    assert client.get("/rest/unsupportedCall.view", params=params).status_code == 404
    assert client.get("/rest/stream", params=params).status_code == 404
    assert (
        client.get(
            "/rest/scrobble", params=dict(params, submission="false")
        ).status_code
        == 200
    )
    assert client.post("/rest/stream", data=params).status_code == 405
    method, report, missing, unknown = rt.store.logs(kind="switch")
    assert method["trace"]["method"] == "POST"
    assert report["trace"]["report"] == "playing"
    assert missing["song"] == report["song"] and missing["song"]
    assert missing["code"] == "song_missing" and missing["trace"]["ranged"]
    assert (
        unknown["route"] == "unsupportedCall.view"
        and unknown["trace"]["client"] == "android"
    )
    assert unknown["trace"]["end"] >= unknown["trace"]["start"] > 0
    assert len(rt.store.logs(kind="reports")) == 1
    assert len(rt.store.logs(kind="unknown")) == 1
    assert rt.store.stats()["unknown"][0]["requests"] == 1
    assert "private_" not in json.dumps(rt.store.logs())


def test_legacy_event_migration(tmp_path):
    import sqlite3
    from zmusic.storage import Store

    db = sqlite3.connect(tmp_path / "zmusic.db")
    db.executescript("""CREATE TABLE events(seq INTEGER PRIMARY KEY,ts INTEGER,rid TEXT,route TEXT,media INTEGER,
        song TEXT,title TEXT,status INTEGER,code TEXT,ms INTEGER,hit INTEGER);
        INSERT INTO events VALUES(1,1,'old','unknown',0,NULL,NULL,404,'unknown_route',0,NULL);
        PRAGMA user_version=1;""")
    db.close()
    for _ in range(2):
        store = Store(tmp_path)
        assert store.logs()[0]["trace"] is None
        assert store.logs()[0]["rid"] == "old"
        store.db.close()


def test_comparison(rt):
    for hit, status, ms in [
        (1, 302, 100),
        (1, 302, 200),
        (0, 302, 600),
        (1, 502, 500),
        (None, 302, 500),
    ]:
        rt.store.record(rt.cfg, "id", "stream", True, {"hit": hit}, status, "ok", ms)
    assert rt.store.stats()["comparison"] == [
        dict(hit=0, samples=1, average=600),
        dict(hit=1, samples=2, average=150),
    ]


def test_cache_concurrency(rt, monkeypatch):
    calls = []

    async def find(client, parent, name, file):
        calls.append(name)
        await asyncio.sleep(0.01)
        return {"n": name, "fid": "23", "pc": "fakepc", "s": 100}

    async def sign(*args):
        calls.append("sign")
        return "url"

    monkeypatch.setattr(cloud, "_find", find)
    monkeypatch.setattr(cloud, "_sign", sign)

    async def batch():
        await asyncio.gather(
            *(
                cloud._cached_sign(
                    None, rt.cfg, ("song",), 100, 7, rt.store, {}, rt.locks
                )
                for i in range(3)
            )
        )

    asyncio.run(batch())
    assert calls == ["song", "sign", "sign", "sign"]
