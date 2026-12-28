"""v0.4.24 字段策略，使用分区隔离的本地资料库和合成候选。"""

import asyncio
import json
import sqlite3

import pytest
from test_release_042 import _service
from test_release_0421 import SONG, legacy, seed
from test_release_043 import _original, _run

from zmusic import (
    batch_store,
    catalog,
    enrichment,
    providers,
    replay,
    workspace,
)
from zmusic import field_policy as policy
from zmusic.batch import BatchRequest
from zmusic.settings import Failure


def command(levels, previous=policy.LEVELS, scope="a"):
    return BatchRequest(
        action="policy_save", scope=scope, levels=levels, previous=previous
    )


@pytest.mark.parametrize(
    "key,value",
    [
        ("title", "可选"),
        ("artist", "中"),
        ("album", ""),
        ("year", "未定义"),
        ("lyrics", None),
        ("coverArt", "额外字段"),
    ],
)
def test_invalid(tmp_path, key, value):
    c = catalog.Catalog(tmp_path)
    levels = policy.LEVELS.copy()
    if value is None:
        del levels[key]
    elif value == "额外字段":
        levels["private"] = levels.pop(key)
    else:
        levels[key] = value
    with pytest.raises(Failure, match="invalid_input"):
        c.run(policy.save, command(levels))
    assert c.run(policy.current, "a") == policy.LEVELS


def test_scope_metrics_stale_reset(tmp_path):
    c = catalog.Catalog(tmp_path)
    c.run(lambda db: seed(db, year=""))
    before = c.run(workspace.overview, "a")["completeness"]
    album = policy.PRESETS["专辑收藏"]
    c.run(policy.save, command(album))
    now = catalog.Catalog(tmp_path).run(workspace.overview, "a")["completeness"]
    assert before["core"] == 100 and now["core"] == 87.5
    assert before["all"] == now["all"] and now["levels"] == album
    assert c.run(policy.current, "b") == policy.LEVELS
    with pytest.raises(Failure, match="selection_changed"):
        c.run(policy.save, command(policy.LEVELS))
    c.run(policy.save, command(policy.LEVELS, album))
    assert before == c.run(workspace.overview, "a")["completeness"]


def test_v15_backup_restore(tmp_path):
    c = catalog.Catalog(tmp_path)
    c.run(legacy)
    before = c.run(_original)
    c.run(
        lambda db: db.executescript(
            "DROP TABLE field_policies; PRAGMA user_version=15;"
        )
    )
    assert c.run(_original) == before
    backup = next(tmp_path.glob("library-*.bak"))
    with sqlite3.connect(backup) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 15
    c.run(policy.save, command(policy.PRESETS["听歌优先"]))
    c.run(c.maintain, "restore", backup.name)
    assert c.run(policy.current, "a") == policy.LEVELS
    assert c.run(_original) == before
    assert c.run(lambda db: db.execute("PRAGMA user_version").fetchone()[0]) == 16


def test_preview_stale_and_passive(tmp_path):
    c = catalog.Catalog(tmp_path)
    c.run(lambda db: seed(db, year=""))
    cmd = BatchRequest(action="preview", scope="a", auto=True)
    old = c.run(batch_store.plan, cmd)
    c.run(policy.save, command(policy.PRESETS["听歌优先"]))
    assert c.run(batch_store.plan, cmd)["skipped"] == {"仅缺可选字段": 1}
    c.run(policy.save, command(policy.PRESETS["专辑收藏"], policy.PRESETS["听歌优先"]))
    with pytest.raises(Failure, match="selection_changed"):
        c.run(
            batch_store.plan,
            cmd.model_copy(update={"action": "start", "token": old["token"]}),
        )
    assert not c.run(
        lambda db: db.execute("SELECT count(*) FROM batches").fetchone()[0]
    )


@pytest.mark.parametrize("level,expected", [("忽略", False), ("可选", True)])
def test_passive_adoption_and_snapshot(tmp_path, monkeypatch, level, expected):
    app = _service(tmp_path)
    levels = dict(policy.LEVELS, year=level)
    calls = []

    async def candidates(cmd, snap, prefs, **kwargs):
        calls.append(kwargs["targets"])
        return [dict(SONG, id="q", source="qq", release="rel")], {}, None

    monkeypatch.setattr(app.online, "candidates", candidates)

    async def flow():
        await app.db(lambda db: seed(db, year="", albumArtist=""))
        await app.execute(command(levels))
        cmd = BatchRequest(action="preview", scope="a", auto=True)
        p = await app.execute(cmd)
        assert ("year" in p["counts"]) == expected
        bid = (
            await app.execute(
                cmd.model_copy(update={"action": "start", "token": p["token"]})
            )
        )["batch"]
        await app.execute(command(policy.LEVELS, levels))
        await app.job
        stats = await app.execute(
            BatchRequest(action="statistics", scope="a", batch=bid)
        )
        assert calls == [{"albumArtist"}]
        assert stats["policy"]["levels"] == levels == stats["completeness"]["levels"]
        assert stats["policy"]["name"] == "自定义模式" and "样本" not in json.dumps(
            stats, ensure_ascii=False
        )
        snap = await app.db(enrichment.snapshot, "a", "x")
        assert bool(snap["local"].get("year")) == expected

    asyncio.run(flow())


@pytest.mark.parametrize("level", ["忽略", "可选"])
def test_reclassify_without_write(tmp_path, monkeypatch, level):
    app = _service(tmp_path)

    async def deny(*args, **kwargs):
        pytest.fail("unexpected network")

    monkeypatch.setattr(providers, "fetch", deny)

    def setup(db):
        legacy(db)
        db.execute("UPDATE batch_items SET fields=?", (json.dumps(["discNumber"]),))

    async def flow():
        await app.db(setup)
        before = await app.db(_original)
        await app.execute(command(dict(policy.LEVELS, discNumber=level)))
        preview, bid = await _run(app)
        assert preview["forecast"] == {"成功": 1} and preview["lookups"] == 0
        assert preview["ignoredOnly" if level == "忽略" else "optionalOnly"] == 1
        stats = await app.execute(
            BatchRequest(action="statistics", scope="a", batch=bid)
        )
        assert stats["routes"] == {"成功": 1} and not stats["activity"]["请求次数"]
        assert not stats["contributions"] and before == await app.db(_original)
        await app.execute(BatchRequest(action="rollback", scope="a", batch=bid))
        assert before == await app.db(_original)

    asyncio.run(flow())


def test_multi_disc_and_ignored():
    opt = {
        "levels": dict(policy.LEVELS, year="可选", track="忽略"),
        "multiAlbums": ["two"],
    }
    assert policy.passive({"albumId": "two"}, opt) == {"track", "year"}
    assert policy.unresolved(
        {},
        opt,
        {"year": "候选值不一致", "track": "无候选", "discNumber": "发行版本有分歧"},
    ) == {"discNumber": "发行版本有分歧"}
    opt["levels"]["discNumber"] = "忽略"
    assert "discNumber" in policy.passive({"discHint": "2"}, opt)


def test_legacy_automatic_retry_uses_original_policy(tmp_path):
    c = catalog.Catalog(tmp_path)
    c.run(legacy)
    c.run(policy.save, command(dict(policy.LEVELS, discNumber="高")))
    cmd = BatchRequest(action="rescore_start", scope="a", batch=1, search=True)
    assert c.run(lambda db: replay.plan(db, cmd, retry=({"x"}, ["qq"]))) is None
    preview = c.run(
        replay.plan,
        cmd.model_copy(update={"action": "rescore_preview", "search": False}),
    )
    assert (
        not preview.get("optionalOnly")
        and preview["policy"]["levels"]["discNumber"] == "高"
    )


def test_details_separate_lyrics_cache(tmp_path, monkeypatch):
    from test_release_0423 import LOCAL, ROW

    from zmusic import domestic, online

    app = _service(tmp_path)
    seen = []

    async def worker(query):
        seen.append(query.get("_skipLyrics", False))
        return [ROW]

    monkeypatch.setattr(domestic, "_qq", worker)

    async def flow():
        await app.db(
            lambda db: db.execute("INSERT INTO online_sources VALUES('qq',1,5)")
        )
        cmd = online.Request(action="search", scope="a", auto=True)
        assert app.online._cache_key(cmd, "qq", ROW) != app.online._cache_key(
            cmd, "qq", dict(ROW, _skipLyrics=True)
        )
        await app.online.resources(cmd, LOCAL, ROW, lyrics=False)
        await app.online.resources(cmd, LOCAL, ROW)
        assert seen == [True, False]

    asyncio.run(flow())


def test_policy_only_year_reclassified(tmp_path, monkeypatch):
    app = _service(tmp_path)

    def setup(db):
        s = seed(db, year="")
        opts = {"auto": True, "sources": ["qq"], "fields": ["year"], "delay": 1}
        db.execute(
            "INSERT INTO batches(scope,state,stamp,options) VALUES('a','完成',1,?)",
            (json.dumps(opts),),
        )
        db.execute(
            """INSERT INTO batch_items(batch,track,state,version,fields,title,candidates)
        VALUES(1,?,'待复核',?,?,'样本',?)""",
            (
                s["track"],
                s["version"],
                json.dumps(["year"]),
                json.dumps([dict(SONG, source="qq", id="q", release="rel")]),
            ),
        )

    async def deny(*args, **kwargs):
        pytest.fail("unexpected network")

    monkeypatch.setattr(providers, "fetch", deny)

    async def flow():
        await app.db(setup)
        await app.execute(command(dict(policy.LEVELS, year="忽略")))
        preview, bid = await _run(app)
        assert preview["ignoredOnly"] == 1 and not preview["samples"]
        assert not (await app.db(enrichment.snapshot, "a", "x"))["current"]
        await app.execute(BatchRequest(action="rollback", scope="a", batch=bid))
        await app.execute(
            command(dict(policy.LEVELS, year="可选"), dict(policy.LEVELS, year="忽略"))
        )
        preview, bid = await _run(app, mode="smart")
        assert (
            preview["samples"]
            and (await app.db(enrichment.snapshot, "a", "x"))["local"]["year"] == "2001"
        )

    asyncio.run(flow())
