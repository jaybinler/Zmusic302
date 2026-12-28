"""用隔离资料库、固定候选和受控时钟验证批次统计与来源调度。"""

import asyncio
import json
import sqlite3
import time
from collections import Counter, defaultdict

import pytest
from test_release_042 import _service
from test_release_043 import _legacy, _original

from zmusic import batch_store, catalog, enrichment, fill_stats, online, providers
from zmusic.batch import BatchRequest
from zmusic.settings import Failure

SONG = dict(
    artist="Singer",
    album="Private album",
    duration="180",
    track="2",
    albumArtist="Singer",
    discNumber="1",
)


def setup(db, titles, sources):
    for n, title in enumerate(titles):
        for source in ("原曲", "getSong"):
            catalog._put(
                db,
                "a",
                str(n),
                source,
                dict(SONG, title=title, path="/private/track.mp3"),
            )
        catalog._put(
            db, "a", str(n), "资源", {"内嵌歌词": "可用", "直连 getCoverArt": "可用"}
        )
    db.executemany(
        "INSERT INTO online_sources VALUES(?,1,5)", ((src,) for src in sources)
    )


async def run(app, fields=None):
    cmd = BatchRequest(
        action="preview",
        scope="a",
        fields=fields or ["year"],
        auto=True,
        incremental=False,
        delay=1,
    )
    p = await app.execute(cmd)
    bid = (
        await app.execute(
            cmd.model_copy(update={"action": "start", "token": p["token"]})
        )
    )["batch"]
    await app.job
    return await app.execute(BatchRequest(action="statistics", scope="a", batch=bid))


def test_v14_backup_metrics_unknown_and_scope(tmp_path):
    app = _service(tmp_path)
    c = app.library.catalog
    c.run(_legacy)
    before = c.run(_original)
    c.run(lambda db: db.executescript("DROP TABLE fill_stats; PRAGMA user_version=14;"))
    assert c.run(_original) == before
    path = next(tmp_path.glob("library-*.bak"))
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 14
    cmd = BatchRequest(action="statistics", scope="a", batch=1)
    data = asyncio.run(app.execute(cmd))
    assert data["performance"] == dict(measured=0, unmeasured=1, platforms={})
    assert data["outstanding"] == {"coverArt+lyrics+year": 1}
    assert data["queueFields"]["待复核"] == {"coverArt": 1, "lyrics": 1, "year": 1}
    assert "Happy Loving" not in json.dumps(data)
    with pytest.raises(Failure, match="not_found"):
        asyncio.run(app.execute(cmd.model_copy(update={"scope": "b"})))
    c.run(c.maintain, "restore", path.name)
    assert c.run(_original) == before


def test_same_query_reuse_and_domestic_before_mb(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def fetch(src, query, timeout):
        calls.append(src)
        assert src == "qq"
        return [
            dict(
                SONG,
                title="Private track",
                source=src,
                id="private-id",
                release="album-key",
                year="2008",
            )
        ]

    monkeypatch.setattr(providers, "fetch", fetch)

    async def flow():
        await app.db(setup, ["Private track"] * 2, ["qq", "mb"])
        data = await run(app)
        assert calls == ["qq", "qq"]
        assert data["contributions"] == {"qq": 2}
        assert data["activity"]["未联网"] == 1
        assert data["performance"]["platforms"]["qq"] == dict(
            calls=2, hits=2, misses=2, candidates=2, cacheRate=50, errorRate=0
        )
        assert not data["outstanding"]
        raw = json.dumps(data)
        for text in (
            "Private",
            "Singer",
            "private-id",
            "album-key",
            "/private/",
            "samples",
            "reasons",
        ):
            assert text not in raw
        assert fill_stats.context.get() is None

    asyncio.run(flow())


@pytest.mark.parametrize(
    "code,route", [("source_rate", "等待重试"), ("source_credentials", "来源不可用")]
)
def test_mb_cooling_and_permanent_errors(tmp_path, monkeypatch, code, route):
    app = _service(tmp_path)
    calls = []

    async def fetch(src, q, timeout):
        calls.append(src)
        error = Failure(502, code)
        error.retry_after = 900
        raise error

    monkeypatch.setattr(providers, "fetch", fetch)

    async def flow():
        rate = code == "source_rate"
        titles = ["Private A", "Private B"] if rate else ["Private A"]
        await app.db(setup, titles, ["mb"])
        data = await run(app)
        assert calls == ["mb"]
        assert data["routes"] == {route: len(titles)}
        assert data["queueFields"][route] == {"year": len(titles)}
        assert data["completeness"]["single"] == {"year": len(titles)}
        stats = data["performance"]["platforms"]["mb"]
        assert stats["failed"] == stats["calls"] == 1 and stats["errorRate"] == 100
        assert stats.get("cooling", 0) == int(rate)
        assert data["diagnostics"]["scheduled"] == (2 if rate else 0)
        if rate:
            due = await app.db(
                lambda db: db.execute(
                    "SELECT min(due) FROM fill_diagnostics"
                ).fetchone()[0]
            )
            assert due > time.time() + 800
            assert not await app.db(batch_store.claim)

    asyncio.run(flow())


def test_cached_full_release_and_recovery(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def fetch(src, q, timeout):
        calls.append(src)
        if len(calls) == 1:
            raise Failure(502, "timeout")
        return [dict(id="release", title="Private album", year="2020")]

    monkeypatch.setattr(providers, "fetch", fetch)

    async def flow():
        await app.db(setup, ["one"], ["qq"])
        cache = fill_stats.ResponseCache()
        stats = defaultdict(Counter)
        token = fill_stats.context.set((cache, stats))
        cmd = online.Request(action="search", scope="a")
        try:
            query = dict(albumLookup="release", positions=True, art=True)
            with pytest.raises(Failure):
                await app.online._read(cmd, "qq", query)
            assert not cache.entries
            first = await app.online._read(cmd, "qq", query)
            first[0]["year"] = "wrong"
            second = await app.online._read(
                cmd, "qq", dict(albumLookup="release", positions=False)
            )
            assert second[0]["year"] == "2020" and len(calls) == 2
            await app.db(
                enrichment.preferences,
                online.Request(action="configure", source="qq", enabled=False),
            )
            with pytest.raises(Failure, match="source_disabled"):
                await app.online._read(cmd, "qq", query)
        finally:
            fill_stats.context.reset(token)

    asyncio.run(flow())


def test_cache_limits_and_no_payload_in_metrics():
    cache = fill_stats.ResponseCache()
    for n in range(140):
        cache.put(str(n), [])
    assert len(cache.entries) == 128 and "0" not in cache and cache.get("139") == []
    cache.put("huge", [{"blob": "x" * (2**21)}])
    assert "huge" not in cache


def test_mb_not_queried_for_lyrics_or_repeated_on_timeout(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def read(cmd, src, q):
        calls.append(src)
        if src == "mb":
            raise Failure(502, "timeout")
        return []

    monkeypatch.setattr(app.online, "_read", read)

    async def flow():
        cmd = online.Request(action="search", scope="a", auto=True)
        for field in ("lyrics", "year"):
            await app.online.candidates(
                cmd,
                {"local": dict(SONG, title="Private", manual=[], missing=[field])},
                {"mb": (True, 5), "qq": (True, 5)},
                batch=True,
                targets=[field],
                mode="smart",
            )
        assert calls == ["qq", "qq", "mb"]

    asyncio.run(flow())


def test_caa_cooling_skips_release_lookup(tmp_path, monkeypatch):
    app = _service(tmp_path)

    async def fail(*args):
        pytest.fail("cooling")

    monkeypatch.setattr(app.online, "_read", fail)

    async def flow():
        app.online.cooldown["caa"] = (1, time.monotonic() + 120)
        _, errors, _ = await app.online.candidates(
            online.Request(action="search", scope="a", auto=True),
            {"local": dict(SONG, title="Private", manual=[], missing=["coverArt"])},
            {"mb": (True, 5), "caa": (True, 5)},
            batch=True,
            targets=["coverArt"],
            mode="smart",
        )
        assert errors == {"caa": "source_cooling"}

    asyncio.run(flow())


def test_unrecognized_historical_diagnostics_are_redacted(tmp_path):
    app = _service(tmp_path)

    def old(db):
        _legacy(db)
        db.execute(
            """INSERT INTO fill_diagnostics SELECT batch,track,?,?,?,'[]',NULL FROM batch_items""",
            (
                json.dumps({"year": "Private title", "Private": "freeform"}),
                json.dumps({"qq": "Private error"}),
                json.dumps({"Private": 1}),
            ),
        )

    app.library.catalog.run(old)
    result = asyncio.run(
        app.execute(BatchRequest(action="statistics", scope="a", batch=1))
    )
    assert "Private" not in json.dumps(result)
    assert result["diagnostics"]["fieldReasons"] == {"year": {"其他原因": 1}}


def test_expired_cooldown_retries_once_with_supported_targets(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def fetch(src, q, timeout):
        calls.append(src)
        if len(calls) == 1:
            raise Failure(503, "source_unavailable")
        return [
            dict(SONG, source=src, title="Private", year="2003", release="rel", id="x")
        ]

    monkeypatch.setattr(providers, "fetch", fetch)

    async def flow():
        await app.db(setup, ["Private"], ["mb"])
        await app.db(
            catalog._put,
            "a",
            "0",
            "资源",
            {"内嵌歌词": "无资源", "直连 getCoverArt": "可用"},
        )
        report = await run(app, ["year", "lyrics"])
        assert report["queueFields"]["等待重试"] == {"year": 1}

        def ready(db):
            db.execute("UPDATE source_health SET until=0")
            db.execute("UPDATE batches SET ended=1")
            db.execute("UPDATE fill_diagnostics SET due=1")

        await app.db(ready)
        app.online.cooldown.clear()
        scope, bid = await app.db(batch_store.claim)
        await app._run(scope, bid)
        assert calls == ["mb", "mb"]
        assert not await app.db(batch_store.claim)
        snap = await app.db(enrichment.snapshot, scope, "0")
        assert snap["local"]["year"] == "2003" and "lyrics" in snap["local"]["missing"]

    asyncio.run(flow())
