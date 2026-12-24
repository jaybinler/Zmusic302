"""使用隔离 SQLite 和合成在线来源验证跨进程恢复及人工决定保护。"""

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from zmusic import batch_store, catalog, enrichment, online, providers
from zmusic.batch import Batches, BatchRequest
from zmusic.settings import Failure

SONG = {"artist": "甲", "album": "首张", "duration": "198", "discNumber": "1"}
LRC = "[00:01.00]第一行\n[02:20.10]第二行"


def _service(folder):
    db = catalog.Catalog(folder)

    async def run(fn, *args):
        return db.run(fn, *args)

    lib = SimpleNamespace(db=run, control=asyncio.Lock(), restoring=False, catalog=db)
    return Batches(online.Online(lib))


@pytest.fixture
def service(tmp_path):
    app = _service(tmp_path)
    db = app.library.catalog
    for sid in ["一", "二", "三", "四", "五"]:
        song = dict(SONG, title=sid, path="/private/音乐/" + sid + ".mp3")
        db.run(catalog._put, "a", sid, "getSong", song)
        db.run(catalog._put, "a", sid, "原曲", song)
        db.run(
            catalog._put,
            "a",
            sid,
            "资源",
            {"内嵌歌词": "可用" if sid == "五" else "无资源"},
        )
    db.run(
        enrichment.preferences,
        online.Request(action="configure", source="lrc", enabled=True),
    )
    return app


def _cmd(action, **kw):
    return BatchRequest(
        action=action, scope="a", fields=["lyrics"], delay=1, auto=True, **kw
    )


async def _start(app, **kw):
    p = await app.execute(_cmd("preview", **kw))
    return (await app.execute(_cmd("start", token=p["token"], **kw)))["batch"]


async def _song(app, sid, action="detail", **kw):
    cmd = online.Request(action="detail", scope="a", sid=sid)
    snap = await app.online.execute(cmd)
    if action == "detail":
        return snap
    return await app.online.execute(
        cmd.model_copy(update={"action": action, "version": snap["version"], **kw})
    )


async def _matched(src, q, timeout):
    return [
        dict(SONG, title=q.split()[0], id="123", source=src, lyrics=LRC, synced=True)
    ]


def test_mixed_retry_rollback(service, monkeypatch):
    calls = []

    async def fake(src, q, timeout):
        calls.append(q[0])
        if q.startswith("二") and calls.count("二") == 1:
            raise Failure(502, "timeout")
        rows = await _matched(src, q, timeout)
        if q.startswith("三"):
            rows[0]["album"] = "其他专辑"
        return rows

    monkeypatch.setattr(providers, "fetch", fake)

    async def flow():
        bid = await _start(service)
        await asyncio.wait_for(service.job, 15)
        result = await service.execute(_cmd("view", batch=bid))
        assert result["counts"] == {"成功": 2, "待复核": 1, "跳过": 1, "失败": 1}
        assert calls == list("一二三四")
        filtered = await service.execute(
            _cmd("view", batch=bid, source="lrc", conflict="专辑不一致", score=80)
        )
        assert [r["sid"] for r in filtered["items"]] == ["三"]
        review = await _song(service, "三", "review", batch=bid)
        assert review["rows"][0]["album"] == "其他专辑"
        await service.execute(
            _cmd("reviewed", batch=bid, sid="三", token=review["state"]["version"])
        )
        await service.execute(_cmd("retry", batch=bid, sid="二"))
        await service.job
        assert calls == list("一二三四二")
        assert (await service.execute(_cmd("preview")))["pending"] == 0
        preview = await service.execute(_cmd("rollbackPreview", batch=bid))
        assert preview["allowed"] == 3
        await _song(service, "一", "edit", fields=["lyrics"], value=LRC + "改")
        await _song(service, "四", "lock", fields=["lyrics"])
        with pytest.raises(Failure, match="selection_changed"):
            await service.execute(_cmd("rollback", batch=bid, token=preview["token"]))
        guarded = await service.execute(_cmd("rollbackPreview", batch=bid))
        assert guarded["reasons"] == {"后续修改或撤销": 1, "已锁定": 1}
        assert await service.execute(
            _cmd("rollback", batch=bid, token=guarded["token"])
        ) == {
            "changed": 1,
            "protected": 2,
        }
        assert (await _song(service, "一"))["local"]["lyrics"] == LRC + "改"
        assert (await _song(service, "四"))["local"]["lyrics"] == LRC
        assert not (await _song(service, "二"))["local"].get("lyrics")
        assert (await service.execute(_cmd("preview")))["pending"] == 1

    asyncio.run(flow())


def test_restart_and_cancel(service, tmp_path, monkeypatch):
    started = asyncio.Event()
    calls = []

    async def fake(src, q, timeout):
        calls.append(q[0])
        if q.startswith("二") and not started.is_set():
            started.set()
            await asyncio.sleep(60)
        return await _matched(src, q, timeout)

    monkeypatch.setattr(providers, "fetch", fake)

    async def flow():
        bid = await _start(service, ids=["一", "二"])
        await asyncio.wait_for(started.wait(), 6)
        service.job.cancel()
        await asyncio.gather(service.job, return_exceptions=True)
        fresh = _service(tmp_path)
        state = await fresh.execute(_cmd("view", batch=bid))
        assert state["jobs"][0]["state"] == "中断"
        assert state["counts"] == {"成功": 1, "待执行": 1}
        await fresh.execute(_cmd("resume", batch=bid))
        await fresh.job
        assert calls == list("一二二")
        assert len((await _song(fresh, "一"))["events"]) == 1
        started.clear()
        bid = await _start(fresh, ids=["三", "四"])
        await fresh.execute(_cmd("pause", batch=bid))
        assert fresh.job.done()
        await fresh.execute(_cmd("cancel", batch=bid))
        assert (await fresh.execute(_cmd("view", batch=bid)))["counts"] == {"已取消": 2}
        assert calls == list("一二二")

    asyncio.run(flow())


def test_scope_preview_lock(service):
    async def flow():
        tracks = await service.execute(_cmd("options"))
        assert len(tracks) == 5 and "private" not in str(tracks)
        opt = {
            "ids": ["一", "五"],
            "folder": tracks[0]["folder"],
            "album": tracks[0]["albumKey"],
        }
        p = await service.execute(_cmd("preview", **opt))
        assert p["total"] == 2 and p["pending"] == 1
        await _song(service, "一", "lock", fields=["lyrics"])
        assert (await service.execute(_cmd("preview", **opt)))["pending"] == 0
        with pytest.raises(Failure, match="field_locked"):
            await _song(service, "一", "edit", fields=["lyrics"], value=LRC)
        with pytest.raises(Failure, match="selection_changed"):
            await service.execute(_cmd("start", token=p["token"], **opt))
        await _song(service, "一", "unlock", fields=["lyrics"])
        assert (await service.execute(_cmd("preview", **opt)))["pending"] == 1
        await _song(service, "一", "lock", fields=["album"])
        await service.db(
            catalog._put, "a", "一", "getSong", dict(SONG, title="一", album="改名")
        )
        assert (await _song(service, "一"))["local"]["album"] == "首张"
        with pytest.raises(Failure, match="invalid_input"):
            await _song(service, "二", "edit", fields=["lyrics"], value="[09:12]错误")

    asyncio.run(flow())


def test_v7_upgrade(service, tmp_path):
    with sqlite3.connect(service.library.catalog.path) as db:
        db.executescript(
            "DROP TABLE batch_items; DROP TABLE batch_events; DROP TABLE batches; DROP TABLE field_locks; DROP TABLE track_dirs; PRAGMA user_version=7;"
        )
    c = catalog.Catalog(tmp_path)
    assert c.run(batch_store.options, "a")[0]["folder"] is None
    with sqlite3.connect(next(tmp_path.glob("library-*.bak"))) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 7
    assert c.run(c.maintain, "check", "")["ok"]


def test_consensus_requires_matching_evidence():
    from zmusic import matching

    local = dict(SONG, title="一", missing=["lyrics"], manual=[])

    def candidate(src, **extra):
        row = dict(SONG, title="一", source=src, id="123", lyrics=LRC, synced=True)
        return matching.assess(local, {**row, **extra})

    first = candidate("lrc")
    assert matching.consensus(local, [first, candidate("qq")]) == ["lyrics"]
    for other in (
        candidate("qq", lyrics=LRC + "改"),
        candidate("lrc"),
        candidate("qq", year="2000"),
        candidate("qq", edition="重制"),
    ):
        assert not matching.consensus(local, [first, other])


def test_cancel_active_network(service, monkeypatch):
    requested = []
    started = asyncio.Event()
    ended = asyncio.Event()

    async def wait(src, q, timeout):
        requested.append(q)
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            ended.set()

    monkeypatch.setattr(providers, "fetch", wait)

    async def flow():
        bid = await _start(service)
        await asyncio.wait_for(started.wait(), 2)
        with pytest.raises(Failure, match="not_found"):
            await service.execute(BatchRequest(action="cancel", batch=bid, scope="b"))
        await service.execute(_cmd("cancel", batch=bid))
        assert ended.is_set() and len(requested) == 1 and not service.online.active
        assert (await service.execute(_cmd("view", batch=bid)))["counts"] == {
            "已取消": 4,
            "跳过": 1,
        }

    asyncio.run(flow())


def test_partial_incremental_and_failure_atomicity(service, monkeypatch):
    monkeypatch.setattr(providers, "fetch", _matched)

    async def flow():
        opts = {"ids": ["一"], "fields": ["lyrics", "year"], "auto": True, "scope": "a"}
        p = await service.execute(BatchRequest(action="preview", **opts))
        bid = (
            await service.execute(
                BatchRequest(action="start", token=p["token"], **opts)
            )
        )["batch"]
        await service.job
        assert (await service.execute(BatchRequest(action="preview", **opts)))[
            "pending"
        ] == 0
        assert (await service.execute(_cmd("view", batch=bid)))["counts"] == {
            "待补查": 1
        }
        await service.db(
            lambda db: db.execute(
                "CREATE TRIGGER no_progress BEFORE UPDATE ON batch_items BEGIN SELECT RAISE(ABORT,'storage'); END"
            )
        )
        bid = await _start(service, ids=["二"])
        await service.job
        assert not (await _song(service, "二"))["current"]
        assert (await service.execute(_cmd("view", batch=bid)))["counts"] == {
            "待执行": 1
        }

    asyncio.run(flow())
