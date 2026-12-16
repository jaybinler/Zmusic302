import asyncio
import json

import httpx
import pytest

from zmusic import cloud
from zmusic.settings import Failure, load


@pytest.mark.parametrize("case,expected", [
    ("ok", None), ("wrong_size", "file_mismatch"), ("duplicate", "ambiguous"),
    ("redirect", "provider_response"), ("cookie", "cookie_field"),
    ("denied", "authorization_unavailable"), ("wrong_id", "signed_file_mismatch"),
    ("missing", "not_found"), ("moved", "directory_changed"),
])
def test_cloud(case, expected, tmp_path, monkeypatch):
    cfg = load("config.example.yaml")
    key = tmp_path / "key"
    key.write_text("fake-token")
    cfg.tgtodrive.token_file = str(key)
    cookie = "UID=123_A; CID=demo; SEID=fake"
    name = "示例.mp3"
    signed = "https://cdn.example.org/song?sig=test"
    calls = []

    def server(req):
        calls.append(req.url.path)
        if req.url.path == "/api/115/openapi-cookie":
            assert req.headers["authorization"] == "Bearer fake-token"
            assert req.method == "POST" and json.loads(req.content) == {}
            if case == "redirect":
                return httpx.Response(302, headers={"Location": "https://example.org"})
            if case == "denied":
                return httpx.Response(503)
            return httpx.Response(200, json={"data": {"cookie": None if case == "cookie" else cookie}})
        assert "authorization" not in req.headers
        assert req.headers["cookie"] == cookie
        assert req.headers["user-agent"] == "Player"
        if req.url.path == "/files":
            parent = int(req.url.params["cid"])
            offset = int(req.url.params["offset"])
            rows = [{"n": "音乐", "cid": "42", "pid": "0"}]
            if parent:
                rows = [{"n": name, "cid": "42", "fid": "23", "pc": "abc", "s": "123"}]
                if case == "duplicate":
                    rows *= 2
                if case == "missing":
                    rows = []
            return httpx.Response(200, json={"state": True, "count": len(rows),
                "offset": offset, "path": [{"cid": 1 if case == "moved" else parent}],
                "data": rows[offset:offset+1]})
        assert req.url.path == "/app/chrome/downurl" and req.method == "POST"
        assert req.content.startswith(b"data=")
        return httpx.Response(200, json={"state": True, "data": "mocked"})

    def decode(data):
        assert data == "mocked"
        return json.dumps({"24" if case == "wrong_id" else "23": {
            "file_name": name, "pick_code": "abc", "file_size": 123, "url": {"url": signed}}})

    monkeypatch.setattr(cloud, "rsa_decrypt", decode)
    job = cloud.resolve(cfg, ("音乐", name), 124 if case == "wrong_size" else 123,
                        "Player", httpx.MockTransport(server))
    if expected:
        with pytest.raises(Failure) as err:
            asyncio.run(job)
        assert err.value.code == expected
        if case != "wrong_id":
            assert "/app/chrome/downurl" not in calls
    else:
        assert asyncio.run(job) == signed
        assert len(calls) == 4
