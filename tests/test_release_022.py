"""扫描、封面和共享取链回归，全程使用模拟上游。"""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from zmusic import cloud
from zmusic.flights import Flights
from zmusic.gateway import create_app
from zmusic.settings import Failure, load
from zmusic.storage import Store


@pytest.mark.parametrize("count", [2, 10, 50])
def test_gateway_burst(rt, monkeypatch, count):
    """模拟同时到达，维持四个处理位和八个排队位。"""

    async def run():
        calls, checks = [], []

        def upstream(req):
            checks.append(req.url.path)
            song = {"id": "song", "path": "/mount/a.mp3", "size": 10}
            return httpx.Response(
                200, json={"subsonic-response": {"status": "ok", "song": song}}
            )

        async def resolve(*args, **kwargs):
            calls.append(1)
            await asyncio.sleep(0)
            return "https://cdn.example.org/a"

        async def validate(url, hosts):
            assert url == "https://cdn.example.org/a"

        monkeypatch.setattr(cloud, "validate", validate)
        app = create_app(rt.cfg, httpx.MockTransport(upstream), resolve, rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            responses = await asyncio.gather(
                *(
                    client.get("/rest/stream?id=song&u=user&t=t&s=s&v=v&c=c")
                    for _ in range(count)
                )
            )
        accepted = min(count, 12)
        assert len(checks) == accepted
        assert sum(r.status_code == 302 for r in responses) == accepted
        assert (
            sum(r.status_code == 503 and r.json()["error"] == "busy" for r in responses)
            == count - accepted
        )
        assert len(calls) == (accepted + 3) // 4

    asyncio.run(run())


@pytest.fixture
def rt(tmp_path):
    cfg = load("config.example.yaml")
    cfg.playback.cdn_hosts = ["cdn.example.org"]
    cfg.mappings[0].mount_115_dir = "/mount"
    store = Store(tmp_path)
    yield SimpleNamespace(cfg=cfg, store=store, locks=[])
    store.db.close()


@pytest.mark.parametrize(
    "suffix,mime,data",
    [
        ("", "application/json", b'{"subsonic-response":{"status":"ok"}}'),
        (".view", "text/xml", b'<subsonic-response status="ok"/>'),
    ],
)
def test_scan(rt, suffix, mime, data):
    route = "/rest/getScanStatus" + suffix

    def upstream(req):
        assert req.url.path == route
        assert req.url.params["u"] == "user"
        return httpx.Response(200, headers={"Content-Type": mime}, content=data)

    with TestClient(create_app(rt.cfg, httpx.MockTransport(upstream))) as client:
        assert client.get(route, params={"u": "user"}).content == data
        assert client.post(route).status_code == 405
        assert client.get("/rest/startScan").status_code == 404


@pytest.mark.parametrize(
    "mime,data,expected",
    [
        ("image/jpeg", b"GIF89a...", "image/gif"),
        ("image/gif", b"\xff\xd8\xff...", "image/jpeg"),
        ("image/jpeg", b"\x89PNG\r\n\x1a\n...", "image/png"),
        ("image/png", b"RIFF1234WEBP...", "image/webp"),
        ("image/png", b"", "empty"),
        ("image/png", b"<html>secret</html>", "unknown"),
        ("text/secret", b"GIF89a...", "blocked"),
        ("image/jpeg", b"\xff\xd8\xff" + bytes(8388608), "limit"),
    ],
    ids=["gif", "jpeg", "png", "webp", "empty", "unknown", "blocked", "limit"],
)
def test_cover(mime, data, expected):
    from zmusic.gateway import _metadata

    async def run():
        def upstream(req):
            return httpx.Response(200, headers={"content-type": mime}, content=data)

        trace = {}
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            job = _metadata(
                client, load("config.example.yaml"), "getCoverArt.view", {}, trace
            )
            if expected.startswith("image/"):
                response = await job
                assert response.headers["content-type"] == expected
                assert response.body == data
                assert trace["cover"] == {
                    "actual": expected,
                    "declared": mime,
                    "bytes": len(data),
                }
            else:
                with pytest.raises(Failure) as err:
                    await job
                assert err.value.status == 502
                assert trace["cover"]["reason"] == expected
            assert "secret" not in json.dumps(trace)

    asyncio.run(run())


@pytest.mark.parametrize("count", [2, 10, 50])
def test_pool(count):
    async def run():
        pool = Flights()
        traces = [{"stages": {}} for _ in range(count)]
        calls = []

        async def work():
            calls.append(1)
            await asyncio.sleep(0)
            return "link"

        results = await asyncio.gather(*(pool.run("key", work, t) for t in traces))
        assert results == ["link"] * count and len(calls) == 1
        assert sum(t["joined"] for t in traces) == count - 1
        await pool.run("key", work, {})
        assert len(calls) == 2

    asyncio.run(run())


def test_cancel_and_retry():
    async def run():
        pool = Flights()
        release = asyncio.Event()
        started = asyncio.Event()

        async def work():
            started.set()
            await release.wait()
            raise Failure(502, "sign_failed")

        leader = asyncio.create_task(pool.run("key", work, {}))
        await started.wait()
        trace = {"stages": {}}
        other = asyncio.create_task(pool.run("key", work, trace))
        await asyncio.sleep(0)
        leader.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader
        release.set()
        with pytest.raises(Failure):
            await other
        assert trace["joined"] and "join" in trace["stages"]
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(pool.run("key", lambda: asyncio.sleep(10), {}), 0.01)
        assert not pool._active
        assert await pool.run("key", lambda: asyncio.sleep(0, result=1), {}) == 1

    asyncio.run(run())


@pytest.mark.parametrize("variant", ["same", "user", "ua", "denied", "config"])
def test_gateway_overlap(rt, monkeypatch, variant):
    async def run():
        checks, signed, validated = [], [], []
        started, release = asyncio.Event(), asyncio.Event()

        def upstream(req):
            checks.append(req.url.params["u"])
            if req.url.params["t"] == "bad":
                return httpx.Response(403)
            song = {"id": "song", "path": "/mount/a.mp3", "size": 10}
            return httpx.Response(
                200, json={"subsonic-response": {"status": "ok", "song": song}}
            )

        async def resolve(cfg, path, size, ua, **kwargs):
            signed.append(ua)
            started.set()
            await release.wait()
            return "https://cdn.example.org/a?sig=secret"

        async def validate(url, hosts):
            validated.append(url)

        monkeypatch.setattr(cloud, "validate", validate)
        app = create_app(rt.cfg, httpx.MockTransport(upstream), resolve, rt)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            params = {
                "u": "user",
                "s": "salt",
                "t": "token",
                "id": "song",
                "c": "app",
                "v": "1",
            }
            first = asyncio.create_task(client.get("/rest/stream", params=params))
            await asyncio.wait_for(started.wait(), 2)
            if variant == "config":
                rt.cfg = rt.cfg.model_copy(deep=True)
            if variant == "user":
                params["u"] = "another"
            params["t"] = "bad" if variant == "denied" else "new"
            headers = {"User-Agent": "other"} if variant == "ua" else {}
            second = asyncio.create_task(
                client.get("/rest/stream", params=params, headers=headers)
            )
            await asyncio.sleep(0)
            release.set()
            a, b = await asyncio.gather(first, second)
            assert a.status_code == (409 if variant == "config" else 302)
            assert b.status_code == (401 if variant == "denied" else 302)
        assert len(checks) == 2
        assert (
            len(signed) == len(validated) == (1 if variant in ("same", "denied") else 2)
        )
        logs = rt.store.logs()
        assert "secret" not in json.dumps(logs)
        assert sum(bool(row["trace"].get("joined")) for row in logs) == int(
            variant == "same"
        )

    asyncio.run(run())
