"""全量、增量、任务恢复和历史对比均使用独立库与模拟上游。"""

import asyncio
from pathlib import Path

import pytest

from zmusic import catalog, investigation, library
from zmusic.runtime import Runtime
from zmusic.settings import Failure


@pytest.fixture
def service(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_bytes(Path("config.example.yaml").read_bytes())
    runtime = Runtime(config, tmp_path)
    runtime.library = library.Library(runtime)
    yield runtime.library
    runtime.store.db.close()


def song(sid, title=None):
    return dict(
        id=sid,
        title=title or sid,
        artist="歌手",
        path="/secret/" + sid + ".mp3",
        size=123,
    )


def run_cmd(action, **options):
    return library.Command(action=action, **options)


AUTH = {"user": "a", "password": "no-save"}


@pytest.mark.parametrize("kind", ["full", "incremental"])
def test_reauthorize_reordered_scan(service, monkeypatch, kind):
    tracks = [song("a"), song("b"), song("c")]
    visits = []

    async def mock(client, auth, route, **params):
        if route == "search3":
            return {"searchResult3": {"song": [] if params["songOffset"] else tracks}}
        visits.append(params["id"])
        if visits == ["a", "b"]:
            raise asyncio.CancelledError()
        return {"song": song(params["id"])}

    monkeypatch.setattr(library, "_request", mock)

    async def check():
        result = await service.execute(run_cmd(kind, **AUTH))
        await service.job
        args = dict(scope=result["scope"], tid=result["id"])
        detail = run_cmd("scanDetail", **args)
        first = await service.execute(detail)
        assert first["task"]["restartable"] and first["task"]["done"] == 1
        assert first["counts"]["待处理"] == 2
        with pytest.raises(Failure):
            await service.execute(run_cmd("restart", **args, user="b", password="bad"))
        tracks[:] = [song("c"), song("a"), song("d"), song("b"), song("b")]
        resumed = library.Library(service.rt)
        assert await resumed.execute(run_cmd("restart", **args, **AUTH)) == result
        await resumed.job
        last = await resumed.execute(detail)
        assert last["task"]["status"] == "完成"
        assert last["task"]["done"] == last["total"] == 4
        assert visits == ["a", "b", "c", "d", "b"]
        assert last["items"][0] == first["items"][0]
        assert last["changes"] == ({"新增": 4} if kind == "incremental" else {})
        with pytest.raises(Failure):
            await resumed.execute(run_cmd("restart", **args, **AUTH))
        assert b"/secret/" not in resumed.catalog.path.read_bytes()

    asyncio.run(check())


def test_delta_and_compare(service, monkeypatch):
    tracks = [song("a"), song("b")]

    async def mock(client, auth, route, **params):
        if route == "search3":
            return {"searchResult3": {"song": [] if params["songOffset"] else tracks}}
        return {"song": next(item for item in tracks if item["id"] == params["id"])}

    monkeypatch.setattr(library, "_request", mock)

    async def check():
        first = await service.execute(run_cmd("full", **AUTH))
        await service.job
        tracks[:] = [song("b", "新标题"), song("a"), song("c")]
        second = await service.execute(run_cmd("incremental", **AUTH))
        await service.job
        scope = second["scope"]
        d = await service.execute(
            run_cmd("scanDetail", scope=scope, tid=second["id"], change="变化")
        )
        assert d["changes"] == {"新增": 1, "变化": 1, "未变化": 1}
        assert d["total"] == 1 and d["items"][0]["sid"] == "b"
        cmd = run_cmd("compareScan", scope=scope, tid=first["id"], sid="b")
        compared = await service.execute(cmd)
        title = next(r for r in compared["items"] if r["field"] == "title")
        assert (title["before"], title["now"], title["source"]) == (
            "b",
            "新标题",
            "极音乐",
        )
        with pytest.raises(Failure):
            await service.execute(cmd.model_copy(update={"scope": "b"}))
        jobs = await service.execute(run_cmd("jobs", scope=scope))
        assert sum(jobs["items"][0]["counts"].values()) == 3
        assert jobs["items"][0]["origin"] == "全库"

    asyncio.run(check())


def test_scoped_controls_and_cancel(service, monkeypatch):
    async def check():
        gate = asyncio.Event()
        entered = asyncio.Event()

        async def mock(client, auth, route, **params):
            if route == "search3":
                return {"searchResult3": {"song": [song("a"), song("b")]}}
            entered.set()
            await gate.wait()
            return {"song": song(params["id"])}

        monkeypatch.setattr(library, "_request", mock)
        start = await service.execute(run_cmd("full", **AUTH))
        await asyncio.wait_for(entered.wait(), 3)
        args = dict(scope=start["scope"], tid=start["id"])
        with pytest.raises(Failure):
            await service.execute(
                run_cmd("cancel", scope=start["scope"], tid=start["id"] + 1)
            )
        await service.execute(run_cmd("pause", **args))
        assert (await service.execute(run_cmd("scanDetail", **args)))["task"][
            "status"
        ] == "暂停"
        await service.execute(run_cmd("resume", **args))
        await service.execute(run_cmd("cancel", **args))
        gate.set()
        await service.job
        info = await service.execute(run_cmd("scanDetail", **args))
        assert info["task"]["status"] == "已取消" and not info["task"]["restartable"]
        assert info["counts"]["未执行"] >= 1

    asyncio.run(check())


def test_unknown_legacy(service):
    c = service.catalog
    c.run(catalog._put, "a", "x", "getSong", {"title": "现在"})
    tid = c.run(investigation.prepare, "a", "full", ["x"], {})
    result = asyncio.run(
        service.execute(run_cmd("compareScan", scope="a", tid=tid, sid="x"))
    )
    assert all(r["before"] == "未记录" for r in result["items"])


def test_thousand_results(service):
    def seed(db):
        tid = investigation.prepare(db, "a", "full", [], {})
        db.executemany(
            "INSERT INTO work(task,sid,state,result) VALUES(?,?,?,?)",
            (
                (
                    tid,
                    str(i),
                    "成功" if i < 990 else "失败",
                    "完整" if i < 870 else "缺失" if i < 990 else "失败",
                )
                for i in range(1000)
            ),
        )
        return tid

    tid = service.catalog.run(seed)

    async def check():
        ids = set()
        for n in range(20):
            page = await service.execute(
                run_cmd("scanDetail", scope="a", tid=tid, page=n)
            )
            assert page["counts"] == {"完整": 870, "缺失": 120, "失败": 10}
            assert page["total"] == 1000 and len(page["items"]) == 50
            ids.update(row["sid"] for row in page["items"])
        assert len(ids) == 1000

    asyncio.run(check())


def test_scope_auto_default_and_override(service, monkeypatch):
    async def mock(client, auth, route, **params):
        if route == "search3":
            return {
                "searchResult3": {"song": [] if params["songOffset"] else [song("x")]}
            }
        return {"song": song("x")}

    monkeypatch.setattr(library, "_request", mock)

    async def check():
        first = await service.execute(run_cmd("full", **AUTH))
        await service.job
        scope = first["scope"]
        await service.execute(
            run_cmd("preferences", scope=scope, fields=["lyrics"], auto_fill=True)
        )

        def enable(db):
            db.execute("INSERT OR REPLACE INTO online_sources VALUES('lrc',1,5)")

        service.catalog.run(enable)
        for params, expected in [({"auto_fill": False}, False), ({}, True)]:
            task = await service.execute(
                run_cmd("incremental", scope=scope, **AUTH, **params)
            )
            await service.job
            detail = await service.execute(
                run_cmd("scanDetail", scope=scope, tid=task["id"])
            )
            assert detail["task"]["auto"] is expected
            if expected:
                assert detail["targetFields"] == ["lyrics"] and detail["task"][
                    "sources"
                ] == ["lrc"]

    asyncio.run(check())
