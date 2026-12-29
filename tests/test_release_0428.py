"""隔离模拟播放器突发扫描、封面版本变化和签发故障。"""

import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError
from test_release_022 import rt  # noqa: F401
from test_release_0427 import OTHER, _song, _write, env  # noqa: F401

from zmusic import cloud
from zmusic.admission import Capacity
from zmusic.gateway import create_app
from zmusic.settings import Failure, Playback, load
from zmusic.storage import Store, digest


def test_scan_range(rt, monkeypatch):  # noqa: F811
    async def scenario():
        rt.cfg.playback.concurrency = 1
        rt.cfg.playback.queue_size = 0
        started, release = asyncio.Event(), asyncio.Event()
        signed, auth = [], []

        def upstream(req):
            auth.append(req.url.params["t"])
            if auth[-1] == "invalid":
                return httpx.Response(403)
            song = {
                "id": "song",
                "path": "/mount/a.mp3",
                "size": 10,
                "coverArt": "example-cover",
            }
            return httpx.Response(
                200, json={"subsonic-response": {"status": "ok", "song": song}}
            )

        async def resolve(*args, **kwargs):
            signed.append(1)
            started.set()
            await release.wait()
            return "https://cdn.example.org/example"

        async def validate(url, hosts):
            assert url.endswith("example")

        monkeypatch.setattr(cloud, "validate", validate)
        app = create_app(rt.cfg, httpx.MockTransport(upstream), resolve, rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:

            def req(token, user="test"):
                return client.get(
                    "/rest/stream",
                    params={
                        "u": user,
                        "t": token,
                        "s": "salt",
                        "c": "player",
                        "v": "1",
                        "id": "song",
                    },
                    headers={"Range": "bytes=0-"},
                )

            first = asyncio.create_task(req("first"))
            await asyncio.wait_for(started.wait(), 2)
            try:
                assert (await req("invalid")).status_code == 401
                assert (await req("test", "another")).status_code == 503
                followers = [asyncio.create_task(req(str(i))) for i in range(3)]
                await asyncio.sleep(0)
            finally:
                release.set()
            responses = await asyncio.gather(first, *followers)
            assert [r.status_code for r in responses] == [302, 302, 302, 503]
        assert len(signed) == 1 and len(auth) == 4
        matched = rt.store.logs(query=digest("example-cover")[:12], titles=False)
        assert len(matched) == 3 and {r["song"] for r in matched} == {
            digest("song")[:12]
        }
        assert "example-cover" not in json.dumps(matched)
        stats = rt.store.stats()["hourly"][0]
        assert (stats["busy"], stats["joined"], stats["duplicates"], stats["peak"]) == (
            2,
            2,
            4,
            1,
        )
        assert {e["trace"]["busyReason"] for e in rt.store.logs(status=503)} == {
            "duplicates",
            "full",
        }

    asyncio.run(scenario())


def test_wait_cleanup():
    async def scenario():
        capacity = Capacity()

        async def take(trace):
            async with capacity.slot(1, 1, 0.03, trace):
                return True

        trace = {}
        async with capacity.slot(1, 0, 1, {}):
            with pytest.raises(Failure, match="busy"):
                await take(trace)
            assert trace["busyReason"] == "timeout"
            task = asyncio.create_task(take({}))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not capacity.waiting and capacity.active == 0 and await take({})

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "bad",
    [
        {"concurrency": 0},
        {"concurrency": 9},
        {"queue_size": 65},
        {"queue_timeout_ms": 99},
        {"queue_timeout_ms": 10001},
    ],
)
def test_settings_limits(bad):
    with pytest.raises(ValidationError):
        Playback(**bad)
    assert Playback().concurrency == 4 and Playback().queue_timeout_ms == 3000


def test_stale_cover(env, tmp_path):  # noqa: F811
    c, scope, data, get, library = env
    old = _song(get)["coverArt"]
    c.run(_write, scope, "one", {"coverArt": OTHER})
    data["getSong"]["song"]["coverArt"] = "remote"
    data["getCoverArt"] = 404
    store = Store(tmp_path)
    records = []
    library.rt.store.record = lambda *args: records.append(args)
    try:
        assert get("getCoverArt", id=old).json()["error"] == "cover_missing"
        store.record(*records[-1])
        logs = store.logs(query=digest(old)[:12])
        assert len(logs) == 1 and logs[0]["song"] == digest("one")[:12]
        assert logs[0]["trace"]["artFallback"] == "cover_stale"
        assert logs[0]["trace"]["upstreamStatus"] == 404
        assert old not in json.dumps(logs)
        data["getCoverArt"] = b"\xff\xd8\xfftest"
        assert get("getCoverArt", id=old).content == data["getCoverArt"]
        forged = old[:-1] + ("0" if old[-1] != "0" else "1")
        assert get("getCoverArt", id=forged).json()["error"] == "cover_inactive"
        assert (
            get("getCoverArt", id=old, u="another").json()["error"] == "cover_inactive"
        )
        assert get("getCoverArt", id=old, p="wrong").status_code == 401
        data["getSong"]["song"]["size"] = 500
        assert get("getCoverArt", id=old).json()["error"] == "cover_identity"
        c.path.write_bytes(b"invalid")
        assert get("getCoverArt", id=old).json()["error"] == "cover_database"
    finally:
        store.db.close()


@pytest.mark.parametrize(
    "status,retry_after,count",
    [
        (429, False, 1),
        (403, False, 1),
        (503, True, 1),
        (503, False, 2),
        (502, False, 2),
        (504, False, 2),
    ],
)
def test_provider_status(tmp_path, status, retry_after, count):
    cfg = load("config.example.yaml")
    token = tmp_path / "token"
    token.write_text("demo")
    cfg.tgtodrive.token_file = str(token)
    details = {}
    calls = []

    def upstream(req):
        if req.url.path == "/api/115/openapi-cookie":
            return httpx.Response(
                200, json={"cookie": "UID=123_A; CID=demo; SEID=sample"}
            )
        if req.url.path == "/files":
            return httpx.Response(
                200,
                json={
                    "state": True,
                    "count": 1,
                    "offset": 0,
                    "path": [{"cid": 0}],
                    "data": [
                        {"n": "demo", "cid": "0", "fid": "23", "pc": "abc", "s": "123"}
                    ],
                },
            )
        assert str(req.url) == cloud.SIGN_URL
        calls.append(1)
        return httpx.Response(
            status, headers={"Retry-After": "60"} if retry_after else {}
        )

    with pytest.raises(Failure):
        asyncio.run(
            cloud.resolve(
                cfg,
                ["demo"],
                123,
                "Player",
                httpx.MockTransport(upstream),
                details=details,
            )
        )
    assert len(calls) == count
    assert details["trace"]["providerStatus"] == {
        "auth": 200,
        "find": 200,
        "sign": status,
    }
    assert details["trace"].get("signRetry") == (status if count == 2 else None)
    assert "demo" not in json.dumps(details)


def test_waiting_ranges_share_queue_position():
    from types import SimpleNamespace

    from zmusic.admission import Admission

    async def scenario():
        cfg = load("config.example.yaml")
        cfg.playback.concurrency = 1
        cfg.playback.queue_size = 1
        admission = Admission()
        request = SimpleNamespace(
            scope={"query_string": b""},
            headers={"user-agent": "demo"},
            query_params=httpx.QueryParams(u="user", id="song", c="app"),
        )

        async def take():
            trace = {"stages": {}, "ranged": True}
            async with admission.enter(request, True, cfg, trace):
                return trace.get("duplicateRange", False)

        async with admission.media.slot(1, 0, 1, {}):
            tasks = [asyncio.create_task(take()) for _ in range(3)]
            await asyncio.sleep(0)
            assert len(admission.media.waiting) == 1 and admission.extra == 2
        assert await asyncio.gather(*tasks) == [False, True, True]
        assert not admission.groups and not admission.pending and not admission.extra

    asyncio.run(scenario())


def test_retry_recovers():
    calls = []

    def server(req):
        calls.append(req.url.path)
        return (
            httpx.Response(502)
            if len(calls) == 1
            else httpx.Response(200, json={"state": True})
        )

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as client:
            assert await cloud._json(client, "POST", cloud.SIGN_URL) == {"state": True}
        assert len(calls) == 2

    asyncio.run(scenario())
