"""国内匿名来源和原生进程故障回归。全部使用本地合成数据。"""

import asyncio
import json
from types import SimpleNamespace

import pytest
from test_release_040 import BASE, LRC, lib  # noqa: F401

from zmusic import domestic, matching, native_music, online
from zmusic.settings import Failure


@pytest.mark.parametrize("src", domestic.SOURCES)
def test_review_and_undo(lib, monkeypatch, src):  # noqa: F811
    api = online.Online(lib)
    calls = []

    async def mock(*args):
        q = args[-1]
        calls.append(q)
        row = dict(BASE, id="song", release="album")
        if isinstance(q, dict):
            assert set(q) <= set(domestic._KEYS)
            row.update(
                lyrics=LRC,
                _image="https://localhost/private?token=secret",
                accesskey="secret",
            )
        return [row]

    monkeypatch.setattr(domestic, "_qq" if src == "qq" else "_worker", mock)

    async def run(action, v="", **kwargs):
        return await api.execute(
            online.Request(
                action=action, scope="a", sid="one", version=v, source=src, **kwargs
            )
        )

    async def flow():
        with pytest.raises(Failure, match="source_disabled"):
            await run("test")
        assert not calls
        await run("configure", enabled=True)
        v = (await run("detail"))["version"]
        result = await run("search", v)
        key = result["token"]
        with pytest.raises(Failure, match="preview_required"):
            await run("save", v, fields=["album"], token=key)
        api.last.clear()
        preview = await run("resources", v, token=key)
        assert "secret" not in json.dumps(preview)
        assert preview["rows"][0]["coverError"] == "invalid_cover"
        assert preview["rows"][0]["synced"]
        with pytest.raises(Failure, match="selection_changed"):
            await run("save", v, fields=["lyrics"], token=key)
        saved = await run("save", v, fields=["lyrics"], token=preview["token"])
        assert saved["local"]["lyrics"] == LRC
        assert src in saved["origins"]["lyrics"]
        restored = await run("undo", saved["version"], fields=["lyrics"])
        assert not restored["local"]["lyrics"]
        await run("configure", enabled=False)
        api.last.clear()
        with pytest.raises(Failure, match="source_disabled"):
            await run("test")
        assert len(calls) == 2

    asyncio.run(flow())


def test_partial_results(lib, monkeypatch):  # noqa: F811
    api = online.Online(lib)

    async def fake(src, query, timeout):
        if src == "qq":
            raise Failure(403, "source_restricted")
        api.last.clear()
        return [dict(BASE, source=src, id="123", loaded=True, lyrics=LRC, synced=True)]

    monkeypatch.setattr(online.providers, "fetch", fake)

    async def flow():
        for src in ("qq", "kugou"):
            await api.execute(
                online.Request(action="configure", source=src, enabled=True)
            )
        cmd = online.Request(action="detail", sid="one", scope="a")
        v = (await api.execute(cmd))["version"]
        result = await api.execute(
            cmd.model_copy(update={"action": "search", "version": v, "auto": True})
        )
        assert result["errors"] == {"qq": "source_restricted"}
        assert result["adopted"] == ["lyrics"]
        assert result["state"]["local"]["lyrics"] == LRC
        assert result["rows"][0]["eligible"]

    asyncio.run(flow())


def test_worker_reap(tmp_path, monkeypatch):
    worker = tmp_path / "stub.py"
    worker.write_text(
        """
import json,sys,os,time
src,q=json.load(sys.stdin)
if q=="exit": os._exit(7)
if q=="hang": time.sleep(30)
if q=="flood": sys.stdout.write("a"*1000000)
print(json.dumps({"rows":[{"id":"1","title":"song"}]}))
""",
        encoding="utf8",
    )
    monkeypatch.setattr(domestic, "_WORKER", worker)
    children = []
    start = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        child = await start(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)

    async def flow():
        for q, error in (
            ("exit", "worker_failed"),
            ("hang", "timeout"),
            ("flood", "worker_limit"),
        ):
            with pytest.raises(Failure, match=error):
                await domestic.fetch("kugou", q, 0.6 if q == "hang" else 5)
            assert children[-1].returncode is not None
        task = asyncio.create_task(domestic.fetch("kugou", "hang", 5))
        while len(children) < 4 and not task.done():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert children[-1].returncode is not None
        assert (await domestic.fetch("kugou", "ok", 5))[0]["id"] == "1"
        assert len(children) == 5 and all(p.returncode is not None for p in children)

    asyncio.run(flow())


def test_version_evidence():
    song = dict(BASE, id="a")
    lyric = {"song": "同名", "singer": "甲、乙", "duration": 198000}
    assert (
        native_music._select_lyric(
            [dict(lyric, song="同名 Live"), dict(lyric, duration=205000)], song
        )
        is None
    )
    assert native_music._select_lyric([lyric], song) == lyric
    row = matching.assess(
        BASE, dict(song, album="华语典藏情歌", lyrics=LRC, synced=True)
    )
    assert not row["eligible"] and row["blocked"]["lyrics"]
    with pytest.raises(PermissionError):
        native_music._body(SimpleNamespace(status=200, body={"code": 429}))


def test_release_must_match(monkeypatch):
    async def wrong(*args):
        return [dict(BASE, id="song", release="other")]

    monkeypatch.setattr(domestic, "_worker", wrong)
    with pytest.raises(Failure, match="selection_changed"):
        asyncio.run(domestic.fetch("netease", {"id": "song", "release": "album"}, 3))


def test_disable_in_progress(lib, monkeypatch):  # noqa: F811
    api = online.Online(lib)
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def pending(*args):
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            stopped.set()

    monkeypatch.setattr(domestic, "_worker", pending)

    async def flow():
        cmd = online.Request(action="configure", source="kugou", enabled=True)
        await api.execute(cmd)
        probe = asyncio.create_task(
            api.execute(cmd.model_copy(update={"action": "test"}))
        )
        await asyncio.wait_for(started.wait(), 2)
        await api.execute(cmd.model_copy(update={"enabled": False}))
        assert stopped.is_set()
        with pytest.raises(Failure, match="source_disabled"):
            await probe
        assert not api.active

    asyncio.run(flow())
