"""v0.4.7 隔离库验证逐字段处理、维护与恢复。"""

import asyncio
import json
import sqlite3
from types import SimpleNamespace

import pytest

from zmusic import (
    audit,
    batch_store,
    catalog,
    enrichment,
    followup,
    investigation,
    online,
    workspace,
)
from zmusic.batch import Batches, BatchRequest
from zmusic.library import Command
from zmusic.settings import Failure


def seed(db):
    song = {"title": "样本", "artist": "歌手", "album": "专辑", "duration": "180"}
    for scope in ("a", "b"):
        for src in ("原曲", "getSong"):
            catalog._put(db, scope, "x", src, song, scope + "file")
        catalog._put(
            db, scope, "x", "资源", {"内嵌歌词": "无资源", "直连 getCoverArt": "无资源"}
        )
    db.execute("INSERT INTO online_sources VALUES('lrc',1,5)")
    snap = enrichment.snapshot(db, "a", "x")
    opt = dict(sources=["lrc"], fields=["year", "lyrics"], auto=True, delay=1)
    db.execute(
        "INSERT INTO batches(scope,state,stamp,options) VALUES('a','完成',1,?)",
        (json.dumps(opt),),
    )
    db.execute(
        """INSERT INTO batch_items(batch,track,state,version,fields,title,reason,original)
      VALUES(1,?,'待复核',?,?,'样本','没有匹配候选','待复核')""",
        (snap["track"], snap["version"], json.dumps(opt["fields"])),
    )
    return snap["version"]


@pytest.fixture
def data(tmp_path):
    c = catalog.Catalog(tmp_path)
    return c, c.run(seed)


def cmd(action, v, fields=None):
    return BatchRequest(
        action=action, batch=1, scope="a", sid="x", token=v, fields=fields or []
    )


def test_ignore_partial_complete_reopen(data):
    c, v = data
    query = Command(action="inbox", scope="a", tid=1)
    assert c.run(workspace.query, query)["total"] == 1
    assert c.run(followup.decide, cmd("ignore", v, ["lyrics"]))["remaining"] == ["year"]
    assert not c.run(workspace.query, query.model_copy(update={"missing": "lyrics"}))[
        "total"
    ]
    with pytest.raises(Failure):
        c.run(followup.decide, cmd("ignore", v, ["album"]))
    with pytest.raises(Failure):
        c.run(followup.decide, cmd("reviewed", v).model_copy(update={"scope": "b"}))
    assert c.run(followup.decide, cmd("reviewed", v))["state"] == "已复核"
    assert not c.run(workspace.query, query)["items"]
    assert (
        c.run(workspace.query, query.model_copy(update={"completed": True}))["total"]
        == 1
    )
    assert c.run(workspace.overview, "a")["metrics"][2:] == [1, 0]
    assert (
        c.run(
            workspace.query,
            query.model_copy(update={"completed": True, "missing": "lyrics"}),
        )["total"]
        == 1
    )
    result = c.run(followup.decide, cmd("reopen", v))
    assert set(result["remaining"]) == {"lyrics", "year"}
    assert len(result["history"]) == 4
    assert c.run(workspace.overview, "a")["metrics"][-1] == 1


def test_no_match_edit_and_stale_candidate(data):
    c, v = data
    edit = online.Request(
        action="edit",
        scope="a",
        sid="x",
        batch=1,
        version=v,
        fields=["year"],
        value="2005",
    )
    after = c.run(batch_store.manual, edit)
    assert after["local"]["year"] == "2005"
    state = c.run(followup.detail, cmd("reviewState", v))
    assert state["stale"] and state["remaining"] == ["lyrics"]
    with pytest.raises(Failure):
        c.run(
            batch_store.review_rows,
            edit.model_copy(update={"version": after["version"]}),
        )
    with pytest.raises(Failure):
        c.run(followup.decide, cmd("reviewed", v))
    with pytest.raises(Failure):
        c.run(
            batch_store.manual,
            edit.model_copy(update={"value": "2006", "version": after["version"]}),
        )
    assert c.run(enrichment.snapshot, "a", "x")["local"]["year"] == "2005"


def test_ignore_suppresses_same_version_dispatch(data):
    c, v = data
    c.run(followup.decide, cmd("ignore", v, ["lyrics"]))

    def dispatch(db):
        tid = investigation.prepare(
            db,
            "a",
            "full",
            ["x"],
            dict(autoFill=True, fields=["lyrics"], sources=["lrc"]),
        )
        db.execute("UPDATE work SET state='成功' WHERE task=?", (tid,))
        workspace.freeze(db, tid, "x", "成功")
        workspace.finish_scan(db, tid, "完成", "")
        return tid

    tid = c.run(dispatch)
    assert c.run(batch_store.claim) is None
    info = c.run(workspace.query, Command(action="scanDetail", scope="a", tid=tid))
    assert info["skipCounts"] == {"已忽略或保留现状": 1}
    assert not info["links"]


def test_v9_backup_restore_and_dependencies(data, tmp_path):
    c, v = data

    def downgrade(db):
        db.executescript(
            "DROP TABLE review_log;ALTER TABLE batch_items DROP COLUMN remaining;PRAGMA user_version=9;"
        )

    c.run(downgrade)
    assert c.run(followup.detail, cmd("reviewState", v))["remaining"] == [
        "year",
        "lyrics",
    ]
    backup = list(tmp_path.glob("library-*.bak"))
    assert len(backup) == 1
    with sqlite3.connect(backup[0]) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 9
    c.run(followup.decide, cmd("ignore", v, ["lyrics"]))
    saved = c.run(c.maintain, "backup", "")["backup"]
    c.run(followup.decide, cmd("reviewed", v))
    before = len(list(tmp_path.glob("*.bak")))
    c.run(c.maintain, "restore", saved)
    assert len(list(tmp_path.glob("*.bak"))) == before + 1
    assert c.run(c.maintain, "check", "")["ok"]
    assert c.run(followup.detail, cmd("reviewState", v))["remaining"] == ["year"]

    def link(db):
        tid = investigation.prepare(db, "a", "full", [], {})
        workspace.finish_scan(db, tid, "完成", "")
        db.execute("INSERT INTO scan_links VALUES(?,1)", (tid,))
        return tid

    tid = c.run(link)
    check = Command(action="estimate", scope="a", tid=tid)
    assert c.run(audit.cleanup, check, c)["protected"] == [
        {"id": tid, "reason": "仍有待复核歌曲"}
    ]
    c.run(followup.decide, cmd("reviewed", v))
    estimate = c.run(audit.cleanup, check, c)
    assert estimate["ids"] == [tid]
    c.run(followup.decide, cmd("reopen", v))
    with pytest.raises(Failure):
        c.run(
            audit.cleanup,
            check.model_copy(update={"action": "cleanup", "token": estimate["token"]}),
            c,
        )


def test_no_match_manual_and_score_filter(data, monkeypatch):
    c, v = data

    async def db(fn, *args):
        return c.run(fn, *args)

    service = Batches(
        online.Online(
            SimpleNamespace(db=db, control=asyncio.Lock(), restoring=False, catalog=c)
        )
    )

    async def empty(*args, **kwargs):
        return [], {}, []

    monkeypatch.setattr(service.online, "candidates", empty)

    async def run():
        preview = BatchRequest(
            action="preview", scope="a", fields=["lyrics"], incremental=False
        )
        result = await service.execute(preview)
        job = await service.execute(
            preview.model_copy(update={"action": "start", "token": result["token"]})
        )
        await service.job
        return job["batch"]

    bid = asyncio.run(run())
    q = Command(action="inbox", scope="a", tid=bid)
    assert c.run(workspace.query, q)["items"][0]["reason"] == "没有匹配候选"

    def add(db):
        db.execute(
            "UPDATE batch_items SET candidates=? WHERE batch=?",
            (
                json.dumps([dict(source="qq", score=91), dict(source="mb", score=70)]),
                bid,
            ),
        )

    c.run(add)
    assert not c.run(
        workspace.query, q.model_copy(update={"source": "mb", "score": 90})
    )["total"]
    assert (
        c.run(workspace.query, q.model_copy(update={"source": "qq", "score": 90}))[
            "total"
        ]
        == 1
    )


def test_preview_bound_to_batch_and_restore(tmp_path):
    from pathlib import Path

    from zmusic.library import Library
    from zmusic.runtime import Runtime

    cfg = tmp_path / "config.yaml"
    cfg.write_bytes(Path("config.example.yaml").read_bytes())
    runtime = Runtime(cfg, tmp_path)
    lib = Library(runtime)
    api = online.Online(lib)
    v = lib.catalog.run(seed)

    async def flow():
        backup = await lib.execute(Command(action="backup"))
        state = await lib.db(enrichment.snapshot, "a", "x")
        row = {"id": "test", "source": "lrc", "year": "2001", "blocked": {}}
        req = online.Request(
            action="save", scope="a", sid="x", version=v, batch=1, fields=["year"]
        )
        token = api._preview(req, state, [row], {}, [])["token"]
        save = req.model_copy(update={"token": token})
        with pytest.raises(Failure):
            await api.execute(save.model_copy(update={"batch": 0}))
        batches = Batches(api)
        await batches.execute(cmd("ignore", v, ["lyrics"]))
        assert token not in api.cache
        token = api._preview(req, state, [row], {}, [])["token"]
        save = save.model_copy(update={"token": token})
        await lib.execute(Command(action="restore", name=backup["backup"]))
        assert not api.cache
        with pytest.raises(Failure):
            await api.execute(save)
        token = api._preview(req, state, [row], {}, [])["token"]
        await api.execute(save.model_copy(update={"token": token}))
        assert (await lib.db(followup.detail, cmd("reviewState", v)))["remaining"] == [
            "lyrics"
        ]

    try:
        asyncio.run(flow())
    finally:
        runtime.store.db.close()


def test_album_and_inbox_counts(data):
    c, v = data
    for sid, album, disc in [("1", "one", "1"), ("2", "one", "2"), ("3", "two", "1")]:
        c.run(
            catalog._put,
            "a",
            sid,
            "getSong",
            dict(title=sid, artist="甲", album="同名", albumId=album, discNumber=disc),
            sid,
        )
    c.run(catalog._put, "a", "4", "getSong", dict(title="无专辑"), "4")
    c.run(catalog._put, "a", "1", "原曲", dict(title="演唱会 Live", artist="乙"))
    groups = c.run(workspace.query, Command(action="albumList", scope="a"))["items"]
    assert sorted(g["songs"] for g in groups if g["album"] == "同名") == [1, 2]
    assert any(g["key"] == "unknown" for g in groups)
    counts = c.run(workspace.query, Command(action="inboxCounts", scope="a"))
    assert counts["conflicts"] == 1
    assert (
        c.run(workspace.query, Command(action="inboxCounts", scope="b"))["conflicts"]
        == 0
    )


def test_rollback_protects_later_batch_and_identity(data):
    c, v = data

    def apply(db):
        snap = enrichment.snapshot(db, "a", "x")
        for bid, field, value in [
            (1, "year", "2000"),
            (2, "year", "2001"),
            (1, "album", "新版"),
        ]:
            if bid == 2:
                db.execute(
                    "INSERT INTO batches(scope,state,options) VALUES('a','完成','{}')"
                )
            req = online.Request(
                action="save",
                scope="a",
                sid="x",
                version=snap["version"],
                fields=[field],
            )
            snap = enrichment.commit(
                db,
                req,
                {field: value, "blocked": {}, "source": "lrc", "id": "row"},
                "自动",
            )
            db.execute(
                "INSERT INTO batch_events VALUES(?,?)", (snap["current"][field], bid)
            )

    c.run(apply)
    plan = c.run(batch_store.rollback_preview, cmd("rollbackPreview", v))
    assert plan["allowed"] == 1 and plan["reasons"] == {"其他批次写入": 1}

    def replace(db):
        db.execute("UPDATE tracks SET identity='changed' WHERE scope='a'")

    c.run(replace)
    assert c.run(batch_store.rollback_preview, cmd("rollbackPreview", v))[
        "reasons"
    ] == {"身份已变化": 2}
