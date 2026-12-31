"""模拟上游签发拒绝和自动恢复，不访问真实曲目。"""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from test_gateway import QUERY, SONG, URL, cfg  # noqa: F401

from zmusic import cloud, sign_guard
from zmusic.gateway import create_app
from zmusic.settings import Failure
from zmusic.sign_guard import Cooling, Refused, SignGuard


@pytest.fixture
def clock(monkeypatch):
    times = [0]

    async def sleep(seconds):
        times[0] += seconds

    monkeypatch.setattr(
        sign_guard,
        "time",
        SimpleNamespace(monotonic=lambda: times[0], time=lambda: times[0]),
    )
    monkeypatch.setattr(sign_guard, "asyncio", SimpleNamespace(sleep=sleep))
    return times


@pytest.mark.parametrize(
    "responses,headers,expected",
    [
        ([405, 200], {}, 302),
        ([405, 405], {}, 503),
        ([405], {"Retry-After": "60"}, 503),
        ([405], {"Allow": "GET"}, 503),
        ([405, 502], {}, 502),
        ([502, 405], {}, 503),
    ],
)
def test_range_recovery(cfg, clock, monkeypatch, responses, headers, expected):  # noqa: F811
    signs = []
    auth = []

    async def validate(url, hosts):
        assert url == URL

    monkeypatch.setattr(cloud, "validate", validate)

    def upstream(req):
        auth.append(req.url.params["id"])
        if req.url.params["t"] == "invalid":
            return httpx.Response(403)
        return httpx.Response(
            200,
            json={
                "subsonic-response": {"status": "ok", "song": {**SONG, "id": auth[-1]}}
            },
        )

    def provider(req):
        assert req.method == "POST" and str(req.url) == cloud.SIGN_URL
        assert req.headers["user-agent"] == "okhttp"
        signs.append(1)
        status = responses[len(signs) - 1] if len(signs) <= len(responses) else 200
        return httpx.Response(
            status, headers=headers if status == 405 else {}, json={"url": URL}
        )

    async def resolver(config, path, size, ua):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(provider), headers={"User-Agent": ua}
        ) as client:
            return (await cloud._json(client, "POST", cloud.SIGN_URL))["url"]

    app = create_app(cfg, httpx.MockTransport(upstream), resolver)
    with TestClient(
        app,
        headers={"User-Agent": "okhttp", "Range": "bytes=0-"},
        follow_redirects=False,
    ) as c:

        def stream(**kw):
            return c.get("/rest/stream", params={**QUERY, **kw})

        first = stream()
        assert first.status_code == expected and len(signs) == len(responses)
        if expected == 302:
            assert first.headers["location"] == URL and clock[0] == 2
        elif expected == 503:
            assert first.json()["error"] == "sign_rejected"
            wait = int(first.headers["retry-after"])
            assert wait == int(
                headers.get("Retry-After", 4 if responses == [405, 405] else 2)
            )
            assert stream(t="invalid").status_code == 401
            second = stream(id="next")
            assert (
                second.status_code == 503 and second.json()["error"] == "sign_cooling"
            )
            assert len(signs) == len(responses) and auth == ["song", "song", "next"]
            clock[0] += wait
            assert stream().status_code == 302
            assert stream().status_code == 302


def test_not_a_playback_failure(clock):
    async def run():
        guard = SignGuard()
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(405))
        ) as c:
            with guard.playback("cfg", "okhttp"), pytest.raises(Failure) as exc:
                await cloud._json(c, "GET", "https://webapi.115.com/files")
            assert exc.value.code == "provider_response"
            with pytest.raises(Refused):
                await cloud._json(c, "POST", cloud.SIGN_URL)
        assert not guard.windows and clock == [0]

    asyncio.run(run())


def test_backoff_and_cancel(clock):
    async def run():
        guard = SignGuard()
        client_config = object()

        async def reject(first):
            raise Refused({"allow": "GET"})

        for delay in (2, 4, 8, 16, 30, 30):
            with guard.playback(client_config, "a"), pytest.raises(Refused) as exc:
                await sign_guard.sign_request(reject, True)
            assert exc.value.retry_after == delay
            with guard.playback(client_config, "b"):
                pass
            clock[0] += delay
        start = asyncio.Event()

        async def hold(first):
            start.set()
            await asyncio.Event().wait()

        with guard.playback(client_config, "a"):
            pending = asyncio.create_task(sign_guard.sign_request(hold, True))
            await start.wait()
            with pytest.raises(Cooling):
                await sign_guard.sign_request(hold, True)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        with guard.playback(client_config, "a"):
            await sign_guard.sign_request(lambda _: asyncio.sleep(0), True)
        assert not guard.windows

    asyncio.run(run())


def test_sign_trace_and_redaction(tmp_path, clock, monkeypatch):
    import json

    from zmusic.settings import load

    config = load("config.example.yaml")
    key = tmp_path / "key"
    key.write_text("demo")
    config.tgtodrive.token_file = str(key)
    details = {}
    calls = []
    row = {"n": "demo.mp3", "cid": "0", "fid": "23", "pc": "abc", "s": "123"}

    def server(req):
        if req.url.path == "/api/115/openapi-cookie":
            return httpx.Response(
                200, json={"cookie": "UID=123_A; CID=demo; SEID=sample"}
            )
        if req.url.path == "/files":
            return httpx.Response(
                200,
                json={"state": True, "cid": 0, "offset": 0, "count": 1, "data": [row]},
            )
        assert str(req.url) == cloud.SIGN_URL and req.method == "POST"
        calls.append(req.content)
        if len(calls) == 1:
            return httpx.Response(405, text="private response")
        return httpx.Response(200, json={"state": True, "data": "placeholder"})

    entry = {
        "file_name": row["n"],
        "file_size": 123,
        "pick_code": "abc",
        "url": {"url": URL},
    }
    monkeypatch.setattr(cloud, "rsa_decrypt", lambda _: json.dumps({"23": entry}))

    async def play():
        with SignGuard().playback(config, "okhttp"):
            return await cloud.resolve(
                config,
                [row["n"]],
                123,
                "okhttp",
                httpx.MockTransport(server),
                details=details,
            )

    assert asyncio.run(play()) == URL
    assert len(calls) == 2 and calls[0] == calls[1]
    assert details["trace"]["providerStatus"] == {"auth": 200, "find": 200, "sign": 200}
    assert details["trace"]["signRetry"] == 405
    assert all(
        s not in json.dumps(details)
        for s in ("demo", "private response", "SEID", "hidden", "okhttp")
    )


def test_http_date(clock):
    assert (
        Refused(
            httpx.Headers({"Retry-After": "Thu, 01 Jan 1970 00:00:40 GMT"})
        ).retry_after
        == 40
    )
