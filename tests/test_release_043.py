"""v8 旧批次复用。模拟平台，不使用真实账号或存量 NAS 数据。"""

import asyncio
import json

import pytest
from test_release_042 import LRC, SONG, _service

from zmusic import batch_store, catalog, enrichment, online, providers, rescore
from zmusic.batch import BatchRequest
from zmusic.settings import Failure

TARGETS = ["lyrics", "coverArt", "year"]


def _legacy(db, n=1):
    options = {
        "auto": True,
        "sources": ["mb", "qq", "lrc"],
        "delay": 2,
        "fields": TARGETS,
    }
    db.execute(
        "INSERT INTO batches(scope,state,stamp,options) VALUES('a','完成',1,?)",
        (json.dumps(options),),
    )
    for i in range(n):
        sid = str(i)
        title = "Happy Loving " + sid
        base = dict(SONG, title="01." + title + ".flac")
        for src in ("原曲", "getSong"):
            catalog._put(db, "a", sid, src, base)
        catalog._put(
            db, "a", sid, "资源", {"内嵌歌词": "无资源", "直连 getCoverArt": "无资源"}
        )
        state = enrichment.snapshot(db, "a", sid)
        items = [
            dict(
                SONG,
                title=title,
                score=0,
                id=sid,
                source="qq",
                release="ALB",
                loaded=True,
                year="2003",
                lyrics=LRC,
            ),
            dict(SONG, title=title, score=0, id=sid, source="lrc", lyrics=LRC),
        ]
        db.execute(
            """INSERT INTO batch_items(batch,track,state,version,signature,fields,title,reason,candidates)
          VALUES(1,?,'待复核',?,'old',?,?,'mb · source_rate',?)""",
            (
                state["track"],
                state["version"],
                json.dumps(TARGETS),
                base["title"],
                batch_store._compact(items),
            ),
        )


def _original(db):
    return [tuple(r) for r in db.execute("SELECT * FROM batch_items WHERE batch=1")]


async def _run(app, **kw):
    cmd = BatchRequest(action="rescore_preview", scope="a", batch=1, **kw)
    p = await app.execute(cmd)
    result = await app.execute(
        cmd.model_copy(update={"action": "rescore_start", "token": p["token"]})
    )
    await app.job
    return p, result["batch"]


def test_legacy_offline(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def fail(*args):
        calls.append(args)
        raise AssertionError

    monkeypatch.setattr(providers, "fetch", fail)

    async def flow():
        await app.db(_legacy, 3)
        before = await app.db(_original)
        p, bid = await _run(app, ids=["0", "1"])
        assert not calls and p["pending"] == 2 and not p["lookups"]
        assert p["outcomes"] == {"部分补全": 2}
        assert p["fields"]["coverArt"]["无值"] == 2
        assert await app.db(_original) == before
        snap = await app.db(enrichment.snapshot, "a", "0")
        assert "lrc" in snap["origins"]["lyrics"] and "qq" in snap["origins"]["year"]
        assert snap["local"]["title"] == "01.Happy Loving 0.flac"
        assert not (await app.db(enrichment.snapshot, "a", "2"))["current"]
        report = await app.execute(BatchRequest(action="report", batch=bid, scope="a"))
        assert report["outcomes"] == {"部分补全": 2}
        assert (
            await app.execute(BatchRequest(action="rollback", scope="a", batch=bid))
        )["changed"] == 4
        assert not (await app.db(enrichment.snapshot, "a", "0"))["current"]
        assert await app.db(_original) == before

    asyncio.run(flow())


def test_only_missing_resource_by_id(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def detail(src, q, timeout):
        calls.append((src, q["id"]))
        return [
            dict(
                q,
                loaded=True,
                coverArt="sample",
                coverSource="qq",
                lyrics=LRC + "其他平台",
                year="2003",
            )
        ]

    monkeypatch.setattr(providers, "fetch", detail)

    async def flow():
        await app.db(_legacy)
        await app.db(
            enrichment.preferences,
            online.Request(action="configure", source="qq", enabled=True),
        )
        p, bid = await _run(app, resources=True)
        assert calls == [("qq", "0")] and p["lookups"] == 1
        assert (await app.execute(BatchRequest(action="view", scope="a", batch=bid)))[
            "counts"
        ] == {"成功": 1}

    asyncio.run(flow())


def test_replay_scope_and_lock(tmp_path):
    app = _service(tmp_path)

    async def flow():
        await app.db(_legacy)
        cmd = BatchRequest(action="rescore_preview", scope="a", batch=1)
        p = await app.execute(cmd)
        with pytest.raises(Failure, match="not_found"):
            await app.execute(cmd.model_copy(update={"scope": "b"}))
        state = await app.db(enrichment.snapshot, "a", "0")
        await app.online.execute(
            online.Request(
                action="lock",
                scope="a",
                sid="0",
                fields=["year"],
                version=state["version"],
            )
        )
        with pytest.raises(Failure, match="selection_changed"):
            await app.execute(
                cmd.model_copy(update={"action": "rescore_start", "token": p["token"]})
            )
        assert (await app.execute(cmd))["skipped"] == {"记录已变化": 1}

    asyncio.run(flow())


def test_dynamic_score_duplicates_and_edition():
    local = dict(
        SONG,
        title="01.Love.mp3",
        album="",
        missing=["album", "year", "lyrics"],
        manual=[],
    )
    row = dict(
        SONG, title="Love", source="qq", id="song", year="2002", release="A", lyrics=LRC
    )
    rank = rescore.rank(local, [row, row.copy()])
    assert len(rank) == 1 and rank[0]["score"] == 100
    assert "album" not in rescore.decide(local, rank, local["missing"])[0]
    ranked = rescore.rank(local, [row, dict(row, source="netease", year="2003")])
    assert set(rescore.decide(local, ranked, local["missing"])[0]) == {
        "album",
        "lyrics",
    }
    for bad in [
        dict(row, title="Love (Live)"),
        dict(row, duration="225"),
        dict(row, artist="乙"),
        dict(row, lyrics="[99:00]错误"),
    ]:
        assert not rescore.decide(local, rescore.rank(local, [bad]), ["lyrics"])[0]


def test_rate_isolation(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def fetch(src, q, timeout):
        calls.append((src, q))
        if src == "mb":
            raise Failure(429, "source_rate")
        return [dict(SONG, title="Happy Loving 0", source="lrc", lyrics=LRC, id="x")]

    monkeypatch.setattr(providers, "fetch", fetch)

    async def flow():
        await app.db(_legacy)
        for s in ("mb", "lrc"):
            await app.db(
                enrichment.preferences,
                online.Request(action="configure", source=s, enabled=True),
            )
        for _ in range(2):
            app.online.last.clear()
            cmd = BatchRequest(
                action="preview",
                scope="a",
                fields=["lyrics"],
                auto=True,
                incremental=False,
            )
            p = await app.execute(cmd)
            bid = (
                await app.execute(
                    cmd.model_copy(update={"action": "start", "token": p["token"]})
                )
            )["batch"]
            await app.job
            assert (
                await app.execute(BatchRequest(action="view", scope="a", batch=bid))
            )["counts"] == {"成功": 1}
            await app.execute(BatchRequest(action="rollback", scope="a", batch=bid))
        assert calls.count(("lrc", "Happy Loving 0 甲")) == 2 and len(calls) == 2

    asyncio.run(flow())
