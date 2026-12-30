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


def test_drive_trial_access(panel, rt):
    from zmusic import drive_trial

    url = "/api/drive-trial"
    assert panel.get(url + "/sample").status_code == 401
    assert panel.post(url, json={"action": "check"}).status_code == 401
    login(rt, panel)
    assert panel.get(url + "/sample").content == drive_trial.SAMPLE
    assert panel.post(url, json={"action": "file"}).status_code == 409
    assert (
        panel.post(url, json={"action": "folder", "path": "/music"}).status_code == 400
    )
    assert panel.post(url, json={"action": "delete"}).status_code == 400


def test_copy_directory_api(panel, rt, monkeypatch, tmp_path):
    import errno

    from zmusic import copy_check, writeback

    out = tmp_path / "copies"
    out.mkdir()
    monkeypatch.setenv("ZMUSIC_COPY_ROOT", str(out))
    monkeypatch.delenv("ZMUSIC_SOURCE_ROOT", raising=False)
    url = "/api/writeback"
    data = {"action": "probe", "scope": "a" * 64}
    assert panel.post(url, json=data).status_code == 401
    login(rt, panel)
    assert panel.post(url, json={**data, "path": "other"}).status_code == 400
    assert panel.post(url, json=data).json()["ok"]
    assert not list(out.iterdir())

    def fail(self, cmd):
        with copy_check.step("复制副本"):
            if cmd.track == 1:
                raise PermissionError(errno.EACCES, "private", "secret-path")
            raise ValueError("private")

    monkeypatch.setattr(writeback.Service, "execute", fail)
    for track, stop in ((1, True), (2, False)):
        response = panel.post(url, json={**data, "action": "copy", "track": track})
        assert response.status_code == 409
        assert "private" not in response.text and "secret-path" not in response.text
        problem = response.json()["problem"]
        assert problem["stage"] == "复制副本" and problem["stop"] is stop
        assert problem["errno"] == (errno.EACCES if stop else None)


def test_music_account_api(panel, rt, monkeypatch):
    path = "/api/music-account"
    secret = "fake-secret-33"
    payload = dict(
        action="save", revision=rt.generation, user="fixture-account", password=secret
    )
    assert panel.post(path, json=payload).status_code == 401
    login(rt, panel)
    before = rt.path.read_bytes()
    response = panel.post(path, json=payload)
    assert response.status_code == 200
    state = response.json()
    assert state["state"] == "ready" and len(state["version"]) == 64
    assert set(state) == {"state", "version"}
    snap = panel.get("/api/config")
    assert snap.json()["account"] == state
    assert rt.path.read_bytes() == before
    for value in (secret, "fixture-account"):
        assert value not in snap.text
        assert value.encode() not in rt.vault.file.read_bytes()
    assert panel.post(path, json=payload).status_code == 409
    assert (
        panel.post(
            path, json={**payload, "version": state["version"], "revision": "stale"}
        ).status_code
        == 409
    )

    async def check(user, password):
        assert (user, password) == ("fixture-account", secret)

    monkeypatch.setattr(rt.library, "test_account", check)
    auth = dict(action="test", revision=rt.generation, saved=state["version"])
    assert panel.post(path, json=auth).json() == {"ok": True}
    assert panel.post(path, json={**auth, "password": "another"}).status_code == 400
    cleared = panel.post(
        path,
        json=dict(action="clear", version=state["version"], revision=rt.generation),
    )
    assert cleared.json() == {"state": "empty", "version": ""}
    assert not rt.vault.file.exists() and not rt.vault.key.exists()
    assert panel.post(path, json=auth).status_code == 409


def test_cdn_rule_save(panel, rt, monkeypatch):
    login(rt, panel)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: pytest.fail("DNS"))
    assert panel.post("/api/host", json={"host": "*.co.uk"}).status_code == 400
    rule = "*.115cdn.net"
    assert panel.post("/api/host", json={"host": rule}).status_code == 200
    assert not rt.cfg.playback.cdn_hosts
    snap = panel.get("/api/config").json()
    snap["config"]["playback"]["cdn_hosts"] = [rule]
    assert panel.post("/api/config", json=snap).status_code == 200
    assert load(rt.path).playback.cdn_hosts == [rule]
    snap = panel.get("/api/config").json()
    snap["config"]["playback"]["cdn_hosts"] = ["*.com.cn"]
    assert panel.post("/api/config", json=snap).status_code >= 400
    assert load(rt.path).playback.cdn_hosts == [rule]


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


@pytest.mark.parametrize("password,mode", [
    ("private_password+&中文", "password"), ("enc:616263646566", "encoded"),
])
def test_password_denied_and_redacted(rt, caplog, password, mode):
    query = {"id": "demo", "u": "private_user", "v": "1.16.1", "c": "LMPlayer", "p": password}
    seen = []

    def upstream(req):
        seen.append(dict(req.url.params))
        return httpx.Response(200, json={"subsonic-response": {
            "status": "failed", "error": {"code": 40, "message": password}
        }})

    caplog.set_level("INFO", logger="zmusic")
    player = LocalClient(gateway.create_app(rt.cfg, httpx.MockTransport(upstream), runtime=rt))
    response = player.get("/rest/stream", params=query | {"format": "mp3"})
    assert response.status_code == 401 and response.json()["error"] == "song_denied"
    assert seen == [query | {"f": "json"}]
    logs = rt.store.logs()
    assert logs[0]["trace"]["authMode"] == mode
    assert logs[0]["trace"]["upstreamStatus"] == 200
    output = json.dumps(logs, ensure_ascii=False) + caplog.text + response.text
    assert all(s not in output for s in (password, "private_password", "private_user", "616263646566"))


@pytest.mark.parametrize("status,expected,code", [
    (401, 401, "unauthorized"), (403, 401, "unauthorized"),
    (404, 404, "cover_missing"), (503, 502, "metadata_status"),
])
def test_cover_status_redaction(rt, status, expected, code):
    transport = httpx.MockTransport(lambda req: httpx.Response(status, text="private_body"))
    player = LocalClient(gateway.create_app(rt.cfg, transport, runtime=rt))
    response = player.get("/rest/getCoverArt.view", params={"p": "private_pass"})
    assert response.status_code == expected and response.json()["error"] == code
    logs = rt.store.logs()
    assert logs[0]["trace"]["upstreamStatus"] == status
    assert logs[0]["trace"]["authMode"] == "password"
    assert "private_" not in json.dumps(logs) + response.text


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


def test_permission_preflight(rt, panel, monkeypatch):
    login(rt, panel)
    snap = panel.get("/api/config").json()
    assert "error" not in snap["permissions"]
    raw = rt.path.read_bytes()

    def deny(*args):
        raise PermissionError

    monkeypatch.setattr("zmusic.runtime.os.replace", deny)
    assert panel.get("/api/config").json()["permissions"]["error"] == "config_readonly"
    assert panel.post("/api/config", json=snap).json()["error"] == "config_readonly"
    assert rt.path.read_bytes() == raw


def test_log_privacy_and_cover(rt, panel):
    login(rt, panel)
    rt.cfg.log_titles = True

    def upstream(req):
        return httpx.Response(
            200, headers={"Content-Type": "image/png"}, content=b"GIF89a..."
        )

    player = LocalClient(
        gateway.create_app(rt.cfg, httpx.MockTransport(upstream), runtime=rt)
    )
    assert player.get("/rest/getCoverArt?id=pic").status_code == 200
    art = gateway.digest("pic")
    assert panel.get("/api/art/" + art).json()["src"].startswith("data:image/gif")
    rt.store.record(
        rt.cfg,
        "test",
        "stream",
        True,
        {"title": "private", "trace": {"track": {"filename": "private.mp3"}}},
        302,
        "ok",
        1,
    )
    assert "private" in panel.get("/api/logs").text
    snap = rt.snapshot()
    snap["config"]["log_titles"] = False
    rt.save(snap["config"], snap["revision"])
    assert "private" not in panel.get("/api/logs").text
    assert panel.get("/api/logs?query=private").json() == []
    assert not rt.store.art
    assert not panel.get("/api/art/" + art).json()["src"]


def test_ranges_and_directory_queries(rt, panel, monkeypatch):
    login(rt, panel)

    async def find(client, parent, name, file):
        return {"cid": "9", "fid": "2", "pc": "p", "n": name, "s": 100}

    async def sign(*args):
        return "https://cdn.example.org/a"

    monkeypatch.setattr(cloud, "_find", find)
    monkeypatch.setattr(cloud, "_sign", sign)
    for i, name in enumerate(("a", "b", "b")):
        d = {"trace": {"stages": {}}}
        asyncio.run(
            cloud._cached_sign(
                None, rt.cfg, ("album", name), 100, 1, rt.store, d, rt.locks
            )
        )
        rt.store.record(rt.cfg, str(i), "stream", True, d, 302, "ok", 10)
    rt.store.record(rt.cfg, "old", "stream", True, {}, 502, "err", 20)
    rt.store.db.execute("UPDATE events SET ts=ts-90000 WHERE rid='old'")
    for hours in [6, 24, 72]:
        rows = panel.get("/api/stats?hours=" + str(hours)).json()["hourly"]
        assert sum(h["total"] for h in rows) == (4 if hours == 72 else 3)
        assert sum(h["dirQueries"] for h in rows) == 2
        assert sum(h["dirHits"] for h in rows) == 1
        assert sum(h["hits"] or 0 for h in rows) == 1
    assert panel.get("/api/stats?hours=0").status_code == 400


def test_benchmark_independent_auth(rt, panel, monkeypatch):
    from zmusic import diagnostics

    login(rt, panel)
    salts = []

    async def lookup(client, cfg, params, details):
        salts.append(params["s"])
        return ("album", "song"), 100

    async def resolve(*args, **kwargs):
        kwargs["details"]["hit"] = len(salts) - 1
        return "https://cdn.example.org/a?sig=hidden"

    async def validate(*args):
        pass

    monkeypatch.setattr(diagnostics, "lookup", lookup)
    monkeypatch.setattr(cloud, "resolve", resolve)
    monkeypatch.setattr(cloud, "validate", validate)
    result = panel.post(
        "/api/probe",
        json={
            "action": "benchmark",
            "query": "1",
            "user": "test",
            "password": "private",
        },
    )
    assert [s["hit"] for s in result.json()["samples"]] == [0, 1]
    assert len(set(salts)) == 2 and not rt.store.logs()
    assert "hidden" not in result.text and "private" not in result.text


def test_checks(rt, panel, monkeypatch):
    from zmusic import scheduler

    login(rt, panel)

    async def fake(runtime, data):
        if data.action == "drive":
            raise Failure(503, "session_expired")
        if data.action == "music":
            raise httpx.ConnectError("private")
        return {"steps": []}

    monkeypatch.setattr(scheduler, "diagnose", fake)
    for service in scheduler.SERVICES:
        panel.post("/api/probe", json={"action": service})
    assert {k: v["code"] for k, v in rt.store.checks.items()} == {
        "drive": "session_expired",
        "music": "network_error",
        "tgtodrive": "ok",
    }
    assert "private" not in panel.get("/api/stats").text

    async def ok(runtime, data):
        return {"steps": []}

    monkeypatch.setattr(scheduler, "diagnose", ok)
    assert panel.post("/api/probe", json={"action": "drive"}).status_code == 200
    assert rt.store.checks["drive"]["code"] == "ok"


def test_check_overlap_and_change(rt, monkeypatch):
    from zmusic import scheduler

    async def run():
        gate = asyncio.Event()

        async def wait(runtime, data):
            await gate.wait()

        monkeypatch.setattr(scheduler, "diagnose", wait)
        task = asyncio.create_task(scheduler.check(rt, "music"))
        await asyncio.sleep(0)
        with pytest.raises(Failure, match="busy"):
            await scheduler.check(rt, "music")
        rt.cfg = rt.cfg.model_copy()
        gate.set()
        await task
        assert not rt.store.checks and not rt.checking

    asyncio.run(run())


def test_schedule_disabled_then_enabled(rt, monkeypatch):
    from zmusic import scheduler

    calls = []

    async def fake(runtime, data):
        calls.append(data.action)
        if data.action == "drive":
            raise Failure(503, "session_expired")

    monkeypatch.setattr(scheduler, "diagnose", fake)

    async def run():
        task = asyncio.create_task(scheduler.schedule(rt))
        await asyncio.sleep(0)
        assert calls == []
        rt.cfg = rt.cfg.model_copy(
            update={"check_enabled": True, "check_minutes": 0.001}
        )
        rt.changed.set()
        async with asyncio.timeout(2):
            while len(rt.store.checks) < 3:
                await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert set(calls) == set(scheduler.SERVICES)
        assert rt.store.checks["drive"]["code"] == "session_expired"
        assert not rt.checking

    asyncio.run(run())


def test_alert_and_track(rt, panel, monkeypatch):
    from zmusic import scheduler

    login(rt, panel)
    rt.cfg.log_titles = True

    def upstream(req):
        song = {
            "id": "1",
            "title": "demo",
            "artist": "singer",
            "album": "album",
            "coverArt": "pic",
            "size": 100,
            "path": "/zspace/extdev/EXAMPLE_DISK/音乐/demo.mp3",
        }
        return httpx.Response(
            200, json={"subsonic-response": {"status": "ok", "song": song}}
        )

    async def expired(*args, **kwargs):
        raise Failure(503, "session_expired")

    player = LocalClient(
        gateway.create_app(rt.cfg, httpx.MockTransport(upstream), expired, rt)
    )
    for _ in range(2):
        assert player.get("/rest/stream?id=1&u=u&t=t&s=s&v=v&c=c").status_code == 503
    assert panel.get("/api/stats").json()["playbackAlerts"] == {
        "drive": "session_expired"
    }
    data = panel.get("/api/logs").json()[0]
    assert data["trace"]["track"] == {
        "artist": "singer",
        "album": "album",
        "art": gateway.digest("pic"),
        "size": 100,
        "filename": "demo.mp3",
    }
    assert "EXAMPLE_DISK" not in json.dumps(data)

    async def ok(runtime, data):
        return {}

    monkeypatch.setattr(scheduler, "diagnose", ok)
    assert panel.post("/api/probe", json={"action": "drive"}).status_code == 200
    assert not rt.store.playback_alerts


def test_compose_and_init(monkeypatch):
    from zmusic import initialize
    from types import SimpleNamespace

    service = yaml.safe_load(Path("compose.yaml").read_text())["services"]["zmusic302"]
    assert service["user"] == "${PUID:-10001}:${PGID:-10001}"
    assert "./secrets:/run/secrets:ro" in service["volumes"]
    init = yaml.safe_load(Path("compose.init.yaml").read_text())["services"]["init"]
    assert init["cap_add"] == ["CHOWN"] and len(init["volumes"]) == 2
    calls = []
    mounts = "1 2 3 4 /config"
    monkeypatch.setattr(
        initialize, "Path", lambda p: SimpleNamespace(read_text=lambda: mounts)
    )
    monkeypatch.setattr(
        initialize,
        "os",
        SimpleNamespace(
            path=SimpleNamespace(islink=lambda p: False, isdir=lambda p: True),
            chown=lambda *args, **kwargs: calls.append(args),
        ),
    )
    with pytest.raises(ValueError):
        initialize.initialize(0, 0)
    with pytest.raises(ValueError):
        initialize.initialize(1001, 1002)
    assert not calls
    mounts += "\n1 2 3 4 /data"
    initialize.initialize(1001, 1002)
    assert calls == [("/config", 1001, 1002), ("/data", 1001, 1002)]
