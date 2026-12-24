"""存量数据回归，全部来源使用离线样本。"""

import asyncio
import json

import pytest
from test_release_042 import SONG, _service
from test_release_043 import _legacy, _original, _run

from zmusic import album_match, catalog, enrichment, evidence, health, online
from zmusic.batch import BatchRequest
from zmusic.settings import Failure


def test_joint_preserves_current(tmp_path):
    app = _service(tmp_path)

    async def flow():
        await app.db(_legacy, 3)
        before = await app.db(_original)
        _, bid = await _run(app, ids=["0"])
        first = await app.db(enrichment.snapshot, "a", "0")
        cmd = BatchRequest(scope="a", batch=bid, action="rescore_preview", joint=True)
        p = await app.execute(cmd)
        assert p["pending"] == 3
        child = await app.execute(
            cmd.model_copy(update=dict(action="rescore_start", token=p["token"]))
        )
        await app.job
        assert (await app.db(enrichment.snapshot, "a", "0"))["current"] == first[
            "current"
        ]
        assert await app.db(_original) == before
        series = await app.execute(cmd.model_copy(update=dict(action="series")))
        assert series["counts"]["target"] == 9 and series["counts"]["online"] == 6
        assert "Happy" not in json.dumps(series)
        assert await app.db(
            lambda db: dict(
                db.execute(
                    "SELECT track,parent FROM fill_links WHERE batch=?",
                    (child["batch"],),
                )
            )
        ) == {1: bid, 2: 1, 3: 1}
        await app.execute(
            BatchRequest(scope="a", batch=child["batch"], action="rollback")
        )
        assert (await app.execute(cmd.model_copy(update=dict(action="series"))))[
            "counts"
        ]["online"] == 2

    asyncio.run(flow())


def test_group_approval(tmp_path):
    app = _service(tmp_path)

    async def flow():
        await app.db(_legacy, 3)
        await app.db(
            enrichment.preferences,
            online.Request(action="configure", source="qq", enabled=True),
        )
        cmd = BatchRequest(scope="a", batch=1, action="groups")
        g = (await app.execute(cmd))["groups"][0]
        apply = cmd.model_copy(
            update=dict(
                action="group_apply", token=g["token"], ids=["0", "1"], fields=["year"]
            )
        )
        child = await app.execute(apply)
        assert child["changed"] == 2
        assert not (await app.db(enrichment.snapshot, "a", "2"))["current"]
        assert (
            "year" in (await app.db(enrichment.snapshot, "a", "0"))["local"]["manual"]
        )
        assert (await app.execute(cmd.model_copy(update=dict(action="series"))))[
            "counts"
        ]["manual"] == 2
        with pytest.raises(Failure):
            await app.execute(apply)
        await app.execute(
            BatchRequest(scope="a", batch=child["batch"], action="rollback")
        )
        assert (
            "year"
            not in (await app.db(enrichment.snapshot, "a", "0"))["local"]["manual"]
        )

    asyncio.run(flow())


def test_book(tmp_path):
    c = _service(tmp_path).library.catalog

    def seed(db):
        _legacy(db)
        for i in range(3):
            song = dict(SONG, albumId="stable", title=str(i))
            if i:
                song.update(year="2001", albumArtist="甲")
            for src in ("原曲", "getSong"):
                catalog._put(db, "a", str(i), src, song)
        snap = enrichment.snapshot(db, "a", "0")
        return album_match.Book(db, "a").select(snap, ["year", "albumArtist"])

    assert c.run(seed)["year"]["year"] == "2001"


def test_match_album():
    songs = {i: dict(SONG, title="曲" + str(i), track=str(i)) for i in (1, 2)}
    items = [dict(title="首张", source="qq", id="A", year="2001")] + [
        dict(s, id=str(i)) for i, s in songs.items()
    ]
    assert album_match.compare(songs, items)[1]["albumScore"] >= 90
    assert not album_match.compare(songs, items + [items[1]])
    items[1]["duration"] = "55"
    assert not album_match.compare(songs, items)


def test_health_persistent(tmp_path):
    c = _service(tmp_path).library.catalog
    c.run(health.record, "mb", 100, "source_rate")
    assert _service(tmp_path).library.catalog.run(health.read, "mb") > 90
    assert health.retry_after("60") >= 60 and not health.retry_after("bad")


def test_series_baseline(tmp_path):
    app = _service(tmp_path)

    async def flow():
        await app.db(_legacy, 3)
        _, child = await _run(app, ids=["0"])
        c = BatchRequest(action="series", scope="a", batch=1, baseline=child)
        assert (await app.execute(c))["counts"]["target"] == 3
        with pytest.raises(Failure):
            await app.execute(c.model_copy(update=dict(baseline=800)))

    asyncio.run(flow())


def test_upgrade_12(tmp_path):
    import sqlite3

    c = _service(tmp_path).library.catalog
    c.run(_legacy)
    before = c.run(_original)
    c.run(
        lambda db: db.executescript(
            "DROP TABLE fill_links;DROP TABLE album_preferences;DROP TABLE source_health;PRAGMA user_version=12;"
        )
    )
    assert c.run(_original) == before
    saved = next(tmp_path.glob("library-*.bak"))
    with sqlite3.connect(saved) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 12
    c.run(c.maintain, "restore", saved.name)
    assert c.run(_original) == before and c.run(c.maintain, "check", "")["ok"]


def test_equivalence():
    a = "[00:01.00]甲\n[00:02.00]乙\n[00:03.00]丙"
    b = "[00:01.15]甲！\n[00:02.15]乙\n[00:03.15]丙"
    assert evidence.equivalent("lyrics", {a: [], b: []})
    for wrong in (
        b.replace("丙", "丁"),
        b.replace("03.15", "03.29"),
        b.replace("03.15", "03.55"),
    ):
        assert not evidence.equivalent("lyrics", {a: [], wrong: []})


def test_probe_stops(tmp_path, monkeypatch):
    from zmusic import batch_store, providers

    app = _service(tmp_path)
    calls = []

    async def fail(src, query, timeout):
        calls.append(src)
        raise Failure(429, "source_rate")

    monkeypatch.setattr(providers, "fetch", fail)

    async def flow():
        await app.db(_legacy, 3)
        await app.db(
            enrichment.preferences,
            online.Request(action="configure", source="qq", enabled=True),
        )
        _, bid = await _run(app, search=True)

        def ready(db):
            db.execute("UPDATE batches SET ended=1 WHERE id=?", (bid,))
            db.execute("UPDATE fill_diagnostics SET due=1")

        await app.db(ready)
        assert not await app.db(batch_store.claim)
        await app.db(lambda db: db.execute("UPDATE source_health SET until=0"))
        scope, child = await app.db(batch_store.claim)
        app.online.cooldown.clear()
        await app._run(scope, child)
        assert calls == ["qq", "qq"]
        d = await app.execute(BatchRequest(action="series", scope=scope, batch=child))
        assert d["routes"].get("重试已结束") == 3
        assert not await app.db(batch_store.claim)

    asyncio.run(flow())


def test_book_auto_write(tmp_path):
    app = _service(tmp_path)

    def seed(db):
        _legacy(db)
        for i in range(3):
            song = dict(SONG, albumId="stable", title=str(i))
            if i:
                song.update(year="2001")
            for src in ("原曲", "getSong"):
                catalog._put(db, "a", str(i), src, song)
        db.execute(
            "UPDATE batch_items SET version=?,candidates='[]'",
            (enrichment.snapshot(db, "a", "0")["version"],),
        )

    async def flow():
        await app.db(seed)
        _, bid = await _run(app, fields=["year"])
        d = await app.execute(BatchRequest(action="series", scope="a", batch=bid))
        assert d["counts"]["local"] == 1
        assert (await app.db(enrichment.snapshot, "a", "0"))["local"]["year"] == "2001"

    asyncio.run(flow())


def test_online_album_cache(tmp_path, monkeypatch):
    app = _service(tmp_path)
    from zmusic import providers

    calls = []

    async def lookup(src, query, timeout):
        calls.append(query)
        if "albumSearch" in query:
            return [dict(id="A", source=src, title="首张")]
        assert query["albumLookup"] == "A"
        return [dict(id="A", source=src, title="首张", year="2006")] + [
            dict(SONG, id=str(i), title="曲目" + str(i), source=src) for i in range(2)
        ]

    monkeypatch.setattr(providers, "fetch", lookup)

    def seed(db):
        _legacy(db, 2)
        for i in range(2):
            song = dict(SONG, title="曲目" + str(i))
            for src in ("原曲", "getSong"):
                catalog._put(db, "a", str(i), src, song)
            snap = enrichment.snapshot(db, "a", str(i))
            db.execute(
                "UPDATE batch_items SET version=?,candidates='[]' WHERE track=?",
                (snap["version"], snap["track"]),
            )

    async def flow():
        await app.db(seed)
        await app.db(
            enrichment.preferences,
            online.Request(action="configure", source="qq", enabled=True),
        )
        _, bid = await _run(app, fields=["year"], search=True, album_search=True)
        assert len(calls) == 2
        assert (await app.execute(BatchRequest(action="series", scope="a", batch=bid)))[
            "counts"
        ]["online"] == 2

    asyncio.run(flow())
