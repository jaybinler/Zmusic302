import asyncio
import json
from base64 import b64encode

import httpx
import p115cipher
import pytest

from zmusic import cloud
from zmusic.settings import Failure, load


@pytest.mark.parametrize("case,expected", [
    ("case", None), ("ok", None), ("wrong_size", "file_mismatch"), ("duplicate", "ambiguous"),
    ("redirect", "provider_response"), ("cookie", "cookie_field"),
    ("denied", "authorization_unavailable"), ("wrong_id", "signed_file_mismatch"),
    ("missing", "not_found"), ("moved", "directory_changed"),
    ("expired", "session_expired"), ("malformed", "sign_decode_failed"),
])
def test_cloud(case, expected, tmp_path, monkeypatch):
    cfg = load("config.example.yaml")
    key = tmp_path / "key"
    key.write_text("fake-token")
    cfg.tgtodrive.token_file = str(key)
    cookie = "UID=123_A; CID=demo; SEID=fake"
    name = "Even If We Did.MP3" if case == "case" else "示例.mp3"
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
            return httpx.Response(200, json={"cookie": None if case == "cookie" else cookie})
        assert "authorization" not in req.headers
        assert req.headers["cookie"] == cookie
        assert req.headers["user-agent"] == "Player"
        if req.url.path == "/files":
            if case == "expired":
                return httpx.Response(200, json={"state": False, "errNo": 990001})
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
        data = b64encode(b"synthetic").decode("ascii")
        return httpx.Response(200, json={"state": True, "data": data})

    def synthetic_block(data):
        # Stub only the server RSA block. Exercise the real reversed-view XOR in rsa_decrypt.
        assert data == b"synthetic"
        records = {"24" if case == "wrong_id" else "23": {
            "file_name": name.lower() if case == "case" else name, "pick_code": "abc", "file_size": 123, "url": {"url": signed}}}
        raw = b"not json" if case == "malformed" else json.dumps(records).encode()
        seed = bytes(range(16))
        reversed_payload = p115cipher.xor(raw, p115cipher.RSA_KEY)[::-1]
        return seed + p115cipher.xor(reversed_payload, p115cipher.rsa_gen_key(seed, 12))

    monkeypatch.setattr(p115cipher, "rsa_decrypt_with_pubkey", synthetic_block)
    job = cloud.resolve(cfg, ("音乐", name.upper() if case == "case" else name), 124 if case == "wrong_size" else 123,
                        "Player", httpx.MockTransport(server))
    if expected:
        with pytest.raises(Failure) as err:
            asyncio.run(job)
        assert err.value.code == expected
        if case not in ("wrong_id", "malformed"):
            assert "/app/chrome/downurl" not in calls
    else:
        assert asyncio.run(job) == signed
        assert len(calls) == 4
