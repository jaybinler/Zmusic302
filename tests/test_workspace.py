"""使用独立数据库验证资料库、扫描快照与补全派发。"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from zmusic import batch_store, catalog, investigation, online, workspace
from zmusic.batch import Batches, BatchRequest
from zmusic.library import Command
from zmusic.settings import Failure


def scan(db, n=1, scope="a"):
    """产生已核实的缺歌词记录和一条未入库失败记录。"""
    opts = {"autoFill": True, "sources": ["lrc"], "fields": ["lyrics"]}
    task = investigation.prepare(db, scope, "full", [], opts)
    for i in range(n):
        sid = str(i)
        song = dict(
            title="歌曲" + sid,
            artist="甲",
            album="同名",
            albumId=str(i % 2),
            year="2020",
            albumArtist="甲",
            duration="120",
            track="1",
            discNumber="1",
        )
        for source in ("getSong", "原曲"):
            catalog._put(db, scope, sid, source, song, "identity" + sid)
        catalog._put(
            db, scope, sid, "资源", {"内嵌歌词": "无资源", "直连 getCoverArt": "可用"}
        )
        db.execute("INSERT INTO work(task,sid,state) VALUES(?,?,'跳过')", (task, sid))
        workspace.freeze(db, task, sid, "跳过")
    db.execute("INSERT INTO work(task,sid,state) VALUES(?,'error','失败')", (task,))
    workspace.freeze(db, task, "error", "失败")
    workspace.finish_scan(db, task, "部分失败", "")
    return task


def request(action, scope="a", **options):
    return Command(action=action, scope=scope, **options)


def test_details_paging_and_freeze(tmp_path):
    c = catalog.Catalog(tmp_path)
    task = c.run(scan, 101)
    c.run(catalog._put, "a", "0", "资源", {"内嵌歌词": "可用"})
    rows = []
    for page in range(3):
        result = c.run(workspace.query, request("scanDetail", tid=task, page=page))
        assert result["counts"] == {"缺失": 101, "失败": 1}
        rows += result["items"]
    assert len({r["sid"] for r in rows}) == 102
    assert rows[0]["gaps"] == ["lyrics"] and rows[0]["current"] == []
    assert rows[0]["state"] == "跳过" and rows[-1]["sid"] == "error"
    assert c.run(workspace.overview, "a")["metrics"] == [101, 2, 100, 0]
    albums = c.run(workspace.query, request("albumList"))
    assert albums["total"] == 2
    filtered = c.run(
        c.overview, "a", "", "", False, 0, "", False, albums["items"][0]["key"], True
    )
    assert filtered["total"] == 50
    with pytest.raises(Failure):
        c.run(workspace.query, request("scanDetail", "b", tid=task))
    assert c.run(workspace.query, request("jobs", stage="active"))["total"] == 1
    c.run(workspace.query, request("cancelDispatch", tid=task))
    assert c.run(workspace.query, request("jobs", stage="closed"))["total"] == 1
    assert c.run(workspace.query, request("jobs", stage="active"))["total"] == 0


def enable(db):
    db.execute("INSERT OR REPLACE INTO online_sources VALUES('lrc',1,5)")


def test_dispatch_and_recovery(tmp_path):
    c = catalog.Catalog(tmp_path)
    tid = c.run(scan, 101)
    c.run(workspace.finish_scan, tid, "部分失败", "")
    assert c.run(batch_store.claim) is None
    assert (
        c.run(workspace.query, request("scanDetail", tid=tid))["dispatch"] == "等待来源"
    )
    c = catalog.Catalog(tmp_path)
    c.run(enable)
    scope, bid = c.run(batch_store.claim)
    assert scope == "a"
    assert c.run(batch_store.claim) is None
    assert c.run(batch_store.view, BatchRequest(action="view", scope=scope, batch=bid))[
        "counts"
    ] == {"待执行": 101}
    second = c.run(scan, 101)
    assert c.run(batch_store.claim) is None
    assert c.run(workspace.query, request("scanDetail", tid=second))["links"] == [
        dict(id=bid, state="运行中")
    ]
    with pytest.raises(Failure):
        c.run(
            batch_store.plan, BatchRequest(action="preview", scope=scope, selected=True)
        )
    with pytest.raises(Failure):
        c.run(batch_store.plan, BatchRequest(action="preview", scope="b", scan=tid))


def test_no_match_pending_and_review(tmp_path, monkeypatch):
    c = catalog.Catalog(tmp_path)
    tid = c.run(scan)
    c.run(enable)
    scope, bid = c.run(batch_store.claim)

    async def db(fn, *args):
        return c.run(fn, *args)

    async def empty(*args, **kw):
        return [], {}, []

    lib = SimpleNamespace(db=db, control=asyncio.Lock(), restoring=False, catalog=c)
    service = Batches(online.Online(lib))
    monkeypatch.setattr(service.online, "candidates", empty)
    asyncio.run(service._run(scope, bid))
    result = c.run(workspace.query, request("inbox", tid=bid))
    assert result["total"] == 1
    assert c.run(workspace.query, request("inbox", "b", tid=bid))["total"] == 0
    assert c.run(workspace.overview, "a")["metrics"][-1] == 1
    snap = c.run(batch_store.store.snapshot, "a", "0")
    cmd = BatchRequest(
        action="reviewed", scope="a", batch=bid, sid="0", token=snap["version"]
    )
    c.run(batch_store.reviewed, cmd)
    assert c.run(workspace.query, request("inbox"))["total"] == 0
    assert c.run(batch_store.view, cmd)["atReview"] == 1
    assert c.run(workspace.query, request("scanDetail", tid=tid))["counts"]["缺失"] == 1


def test_cancel_and_settings(tmp_path):
    c = catalog.Catalog(tmp_path)
    c.run(
        workspace.query,
        request("preferences", name="家庭", auto_fill=True, fields=["lyrics"]),
    )
    assert c.run(workspace.preferences, "a")["auto"]
    assert not c.run(workspace.preferences, "b")["auto"]
    tid = c.run(scan)
    with pytest.raises(Failure):
        c.run(workspace.query, request("cancelDispatch", "b", tid=tid))
    c.run(workspace.query, request("cancelDispatch", tid=tid))
    c.run(enable)
    assert c.run(batch_store.claim) is None
    assert "identity0" not in json.dumps(
        c.run(workspace.query, request("scanDetail", tid=tid))
    )


def test_linked_retry_and_selection(tmp_path):
    c = catalog.Catalog(tmp_path)
    tid = c.run(scan, 3)
    c.run(enable)
    preview = BatchRequest(
        action="preview", scope="a", scan=tid, scan_query="歌曲1", scan_field="lyrics"
    )
    assert c.run(batch_store.plan, preview)["pending"] == 1
    scope, bid = c.run(batch_store.claim)

    def fail(db):
        db.execute("UPDATE batch_items SET state='失败' WHERE batch=?", (bid,))
        db.execute("UPDATE batches SET state='完成' WHERE id=?", (bid,))

    c.run(fail)
    cmd = BatchRequest(action="retry", scope=scope, batch=bid, linked=True, sid="1")
    child = c.run(batch_store.transition, cmd)
    assert child != bid
    old = c.run(batch_store.view, cmd)
    assert old["counts"] == {"失败": 3} and old["retries"] == [child]
    assert c.run(batch_store.view, cmd.model_copy(update={"batch": child}))[
        "counts"
    ] == {"待执行": 1}
    detail = c.run(workspace.query, request("scanDetail", tid=tid, q="歌曲1"))
    assert len(detail["items"][0]["destinations"]) == 2


def test_cleanup_protection_and_id_reuse(tmp_path):
    from zmusic import audit

    c = catalog.Catalog(tmp_path)
    tid = c.run(scan)
    cmd = request("estimate", tid=tid)
    assert not c.run(audit.cleanup, cmd, c)["ids"]
    c.run(workspace.query, request("cancelDispatch", tid=tid))
    preview = c.run(audit.cleanup, cmd, c)
    assert preview["ids"] == [tid]
    c.run(
        audit.cleanup,
        cmd.model_copy(update={"action": "cleanup", "token": preview["token"]}),
        c,
    )
    assert c.run(scan) > tid
    with pytest.raises(Failure):
        c.run(workspace.query, request("scanDetail", tid=tid))


def test_idempotency_is_scoped(tmp_path):
    c = catalog.Catalog(tmp_path)
    task = c.run(investigation.prepare, "a", "full", [], {"requestId": "aa"})
    assert c.run(workspace.previous, "a", "scan", "aa") == task
    assert c.run(workspace.previous, "b", "scan", "aa") is None
    assert c.run(workspace.previous, "a", "batch", "aa") is None
    tid = c.run(scan)
    c.run(enable)
    cmd = BatchRequest(action="preview", scope="a", scan=tid, request_id="aa")
    token = c.run(batch_store.plan, cmd)["token"]
    start = cmd.model_copy(update={"action": "start", "token": token})
    bid = c.run(batch_store.plan, start)

    async def db(fn, *args):
        return c.run(fn, *args)

    lib = SimpleNamespace(db=db, control=asyncio.Lock(), restoring=False, catalog=c)
    service = Batches(online.Online(lib))
    assert asyncio.run(service.execute(start)) == {"batch": bid}
    assert service.job is None
