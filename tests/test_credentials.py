"""仅使用临时持久化目录，不连接真实上游。"""

import asyncio
from pathlib import Path

import pytest

from zmusic import library
from zmusic.credentials import MusicAuth
from zmusic.runtime import Runtime
from zmusic.settings import Failure


@pytest.fixture
def rt(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_bytes(Path("config.example.yaml").read_bytes())
    runtime = Runtime(config, tmp_path)
    yield runtime
    runtime.store.db.close()


def test_restart_rotate_and_temporary(rt):
    pair = ("音乐账号", "临时测试值 ")
    first = rt.save_account("", pair)
    old = MusicAuth(saved=first["version"])
    restarted = Runtime(rt.path, rt.path.parent)
    try:
        assert old.resolve(restarted) == pair
        assert MusicAuth(user="other", password="fake").resolve(restarted) == (
            "other",
            "fake",
        )
        assert old.resolve(restarted) == pair
        cipher = rt.vault.file.read_bytes()
        second = restarted.save_account(first["version"], pair)
        assert cipher != rt.vault.file.read_bytes()
        assert MusicAuth(saved=second["version"]).resolve(rt) == pair
        with pytest.raises(Failure, match="account_changed"):
            old.resolve(rt)
    finally:
        restarted.store.db.close()


@pytest.mark.parametrize("damage", ["key", "tamper", "upstream", "truncated"])
def test_fail_closed(rt, damage):
    v = rt.save_account("", ("a", "b"))["version"]
    if damage == "key":
        rt.vault.key.unlink()
    if damage == "tamper":
        buf = bytearray(rt.vault.file.read_bytes())
        buf[-1] ^= 1
        rt.vault.file.write_bytes(buf)
    if damage == "upstream":
        rt.cfg.server.upstream = "https://other.invalid"
    if damage == "truncated":
        rt.vault.file.write_bytes(b"bad")
    status = rt.snapshot()["account"]
    assert status["state"] == "broken"
    with pytest.raises(Failure):
        MusicAuth(saved=v).resolve(rt)
    with pytest.raises(Failure):
        rt.save_account(status["version"], ("new", "new"))
    assert rt.save_account(status["version"], None)["state"] == "empty"


def test_failed_write_keeps_previous_account(rt, monkeypatch):
    v = rt.save_account("", ("old", "oldpass"))["version"]

    def fail(*args):
        raise OSError()

    monkeypatch.setattr("zmusic.runtime._replace", fail)
    with pytest.raises(Failure, match="account_write_failed"):
        rt.save_account(v, ("new", "newpass"))
    assert MusicAuth(saved=v).resolve(rt) == ("old", "oldpass")


def test_scope_and_auth(rt, monkeypatch):
    v = rt.save_account("", ("library-user", "example-pass"))["version"]
    lib = library.Library(rt)
    calls = []

    async def run(cfg, scope, kind, auth, ids):
        calls.append((scope, kind, auth["u"]))
        assert "p" not in auth and "example-pass" not in str(auth)

    monkeypatch.setattr(lib, "_run", run)

    async def scan():
        with pytest.raises(Failure, match="scope_mismatch"):
            await lib.execute(
                library.Command(action="tags", scope="a", ids=["1"], saved=v)
            )
        await lib.execute(library.Command(action="full", saved=v))
        await lib.job

    asyncio.run(scan())
    assert calls == [(library._scope(rt.cfg, "library-user"), "full", "library-user")]
    dump = lib.catalog.run(lambda db: "".join(db.iterdump()))
    assert all(k not in dump for k in ("library-user", "example-pass", v))
