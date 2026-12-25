"""AcoustID 配置回归；全部请求均由测试用的本地响应处理。"""

import asyncio
import json

import httpx
import pytest
from test_release_0411 import cmd, service

from zmusic.settings import Failure


def transport(monkeypatch, handler):
    """只在当前用例内以模拟传输替代 HTTP 连接。"""
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
    )


@pytest.mark.parametrize(
    "action,status,code,expected",
    [
        ("link", 403, 4, "app_invalid"),
        ("link", 400, 17, "app_invalid"),
        ("link", 403, None, "link_denied"),
        ("save_check", 401, None, "auth_denied"),
        ("save_check", 403, 6, "user_invalid"),
        ("save_check", 200, 21, "user_required"),
        ("save_check", 400, 5, "unavailable"),
        ("link", 503, None, "unavailable"),
        ("link", 429, None, "rate"),
        ("link", 400, 14, "rate"),
        ("save_check", 200, None, "response"),
    ],
)
def test_errors(tmp_path, monkeypatch, action, status, code, expected):
    app = service(tmp_path)

    def respond(req):
        assert req.headers["Acoustid-App-Key"] == "private-app"
        assert "private" not in str(req.url)
        if action == "link":
            assert "Acoustid-User-Key" not in req.headers
        else:
            assert req.headers["Acoustid-User-Key"] == "private-user"
        body = (
            json.dumps(
                dict(status="error", error=dict(code=code, message="private-user"))
            )
            if code
            else "private-user"
        )
        return httpx.Response(status, content=body, headers={"Retry-After": "90"})

    transport(monkeypatch, respond)

    async def run():
        c = cmd(action, app_key="private-app", user_key="private-user")
        with pytest.raises(Failure) as ex:
            await app.execute(c)
        assert ex.value.code == "acoustid_" + expected
        assert "private" not in str(ex.value)
        assert not (tmp_path / "acoustid.enc").exists()
        if expected == "rate":
            assert ex.value.retry_after >= 90
            with pytest.raises(Failure) as cooldown:
                await app.execute(c)
            assert cooldown.value.code == "acoustid_cooling"
            assert cooldown.value.retry_after >= 89

    asyncio.run(run())


@pytest.mark.parametrize(
    "state", ["unknown", "expired", "declined", "revoked", "pending"]
)
def test_existing_preserved(tmp_path, monkeypatch, state):
    app = service(tmp_path)

    def handler(req):
        return httpx.Response(200, json={"status": "ok", "key": {"state": state}})

    transport(monkeypatch, handler)

    async def run():
        old = await app.execute(cmd("save", app_key="old", user_key="old-user"))
        raw = (tmp_path / "acoustid.enc").read_bytes()
        with pytest.raises(Failure) as e:
            await app.execute(
                cmd(
                    "save_check",
                    version=old["version"],
                    app_key="new",
                    user_key="new-user",
                )
            )
        assert e.value.code == "acoustid_" + state
        assert (tmp_path / "acoustid.enc").read_bytes() == raw
        app.client.last = 0
        assert (await app.execute(cmd("check", version=old["version"])))[
            "approval"
        ] == state

    asyncio.run(run())


@pytest.mark.parametrize(
    "exception,code", [(httpx.ReadTimeout, "timeout"), (httpx.ConnectError, "network")]
)
def test_network(tmp_path, monkeypatch, exception, code):
    app = service(tmp_path)

    def respond(req):
        raise exception("private", request=req)

    transport(monkeypatch, respond)
    with pytest.raises(Failure) as failure:
        asyncio.run(app.execute(cmd("link", app_key="private")))
    assert failure.value.code == "acoustid_" + code
    assert "private" not in str(failure.value)


def test_save_and_check(tmp_path, monkeypatch):
    app = service(tmp_path)
    calls = []

    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(200, json={"status": "ok", "key": {"state": "approved"}})

    transport(monkeypatch, handler)

    async def run():
        with pytest.raises(Failure) as error:
            await app.execute(cmd("save_check", app_key="same", user_key="same"))
        assert error.value.code == "acoustid_same_keys" and not calls
        result = await app.execute(
            cmd("save_check", app_key="private-app", user_key="private-user")
        )
        assert result["approval"] == "approved" and not result["enabled"]
        assert calls == ["/v2/user/link_status"]
        assert "private" not in json.dumps(result)
        assert b"private" not in (tmp_path / "acoustid.enc").read_bytes()
        app.client.last = 0
        enabled = await app.execute(cmd("enable", version=result["version"]))
        assert enabled["enabled"]
        with pytest.raises(Failure) as stale:
            await app.execute(cmd("disconnect", version=result["version"]))
        assert stale.value.code == "account_changed"

    asyncio.run(run())


def test_lookup_compatible(tmp_path, monkeypatch):
    app = service(tmp_path)
    transport(
        monkeypatch,
        lambda req: httpx.Response(403, json={"status": "error", "error": {"code": 6}}),
    )
    with pytest.raises(Failure) as failure:
        asyncio.run(app.client.request("lookup", "app", "user", {}))
    assert failure.value.code == "source_credentials"


@pytest.mark.parametrize(
    "expires,expected",
    [("2000-01-01T00:00:00Z", "acoustid_expired"), ("not-a-time", "acoustid_response")],
)
def test_bad_expiry(tmp_path, monkeypatch, expires, expected):
    app = service(tmp_path)
    transport(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={
                "status": "ok",
                "user": {
                    "apikey": "private",
                    "link": {"code": "TEST-1234", "expires": expires},
                },
            },
        ),
    )
    with pytest.raises(Failure) as exc:
        asyncio.run(app.execute(cmd("link", app_key="fixture")))
    assert exc.value.code == expected
    assert not (tmp_path / "acoustid.enc").exists()


def test_revoked_disables_existing_key(tmp_path, monkeypatch):
    app = service(tmp_path)
    states = iter(["approved", "revoked"])
    transport(
        monkeypatch,
        lambda req: httpx.Response(
            200, json={"status": "ok", "key": {"state": next(states)}}
        ),
    )

    async def run():
        saved = await app.execute(cmd("save", app_key="app", user_key="private"))
        enabled = await app.execute(cmd("enable", version=saved["version"]))
        app.client.last = 0
        checked = await app.execute(cmd("check", version=enabled["version"]))
        assert not checked["enabled"] and checked["approval"] == "revoked"
        assert not (await service(tmp_path).execute(cmd("status")))["enabled"]

    asyncio.run(run())
