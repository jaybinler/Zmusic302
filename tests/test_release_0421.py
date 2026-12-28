"""字段分级及真实批次控制器回归，使用隔离的合成资料。"""

import asyncio
import json

import pytest
from test_release_042 import _service
from test_release_043 import _run, _original

from zmusic import (
    batch_store,
    catalog,
    enrichment,
    matching,
    providers,
    rescore,
    workspace,
    field_policy,
)
from zmusic.batch import BatchRequest
from zmusic.library import Command

SONG = dict(
    title="样本",
    artist="甲",
    album="专辑",
    year="2001",
    track="1",
    albumArtist="甲",
    duration="180",
)


def seed(db, path="", **changes):
    song = dict(SONG, path=path, **changes)
    for source in ("原曲", "getSong"):
        catalog._put(db, "a", "x", source, song)
    catalog._put(db, "a", "x", "资源", {"内嵌歌词": "可用", "直连 getCoverArt": "可用"})
    db.execute("INSERT INTO online_sources VALUES('qq',1,5)")
    return enrichment.snapshot(db, "a", "x")


def test_optional_disc_and_metrics(tmp_path):
    c = catalog.Catalog(tmp_path)
    assert c.run(workspace.overview, "a")["completeness"]["all"] is None
    c.run(seed)
    metrics = c.run(workspace.overview, "a")["completeness"]
    assert metrics["core"] == 100 and metrics["all"] == 88.89
    assert metrics["onlyDisc"] == metrics["coreComplete"] == 1
    cmd = BatchRequest(action="preview", scope="a", auto=True)
    assert c.run(batch_store.plan, cmd)["skipped"] == {"仅缺可选碟号": 1}
    assert (
        c.run(batch_store.plan, cmd.model_copy(update={"fields": ["discNumber"]}))[
            "pending"
        ]
        == 1
    )


@pytest.mark.parametrize(
    "path",
    [
        "/private/CD02/song.mp3",
        "/private/Disc 2 - song.flac",
        "/private/第2碟/song.flac",
    ],
)
def test_disc_hint_without_path_leak(tmp_path, path):
    c = catalog.Catalog(tmp_path)
    s = c.run(seed, path)
    assert s["local"]["discHint"] == "2" and "private" not in str(s)
    assert (
        c.run(batch_store.plan, BatchRequest(action="preview", scope="a", auto=True))[
            "pending"
        ]
        == 1
    )
    row = dict(SONG, source="qq", id="1", release="r", discNumber="1")
    assert "碟号不一致" in matching.assess(s["local"], row)["conflicts"]
    assert not rescore.decide(
        s["local"], rescore.rank(s["local"], [row]), ["discNumber"], "smart"
    )[0]


def test_missing_disc_never_blocks_otherwise_matching_recording():
    local = dict(SONG, year="", manual=[], missing=["year"])
    row = dict(SONG, source="qq", id="1", release="r", discNumber="2")
    assert matching.assess(local, row)["eligible"]
    assert (
        "year"
        in rescore.decide(local, rescore.rank(local, [row]), ["year"], "strict")[0]
    )
    assert not matching.assess(dict(local, discNumber="1"), row)["eligible"]
    assert field_policy.unresolved(local, {}, {"discNumber": "候选值不一致"})


def legacy(db):
    s = seed(db)
    opts = dict(auto=True, sources=["qq"], fields=["discNumber"], delay=1)
    db.execute(
        "INSERT INTO batches(scope,state,stamp,options) VALUES('a','完成',1,?)",
        (json.dumps(opts),),
    )
    db.execute(
        """INSERT INTO batch_items(batch,track,state,version,fields,title)
     VALUES(1,?,'待复核',?,?,'样本')""",
        (s["track"], s["version"], json.dumps(opts["fields"])),
    )


def test_offline_reclassification_rollback(tmp_path, monkeypatch):
    app = _service(tmp_path)

    async def fail(*args):
        pytest.fail("offline")

    monkeypatch.setattr(providers, "fetch", fail)

    async def run():
        await app.db(legacy)
        before = await app.db(_original)
        cmd = Command(action="inbox", scope="a", required_fields=["discNumber"])
        assert (await app.db(workspace.query, cmd))["total"] == 1
        assert not (
            await app.db(
                workspace.query,
                cmd.model_copy(update={"required_fields": ["year", "discNumber"]}),
            )
        )["total"]
        preview, bid = await _run(app)
        assert preview["before"] == {"待复核": 1} and preview["forecast"] == {"成功": 1}
        report = await app.execute(BatchRequest(action="report", scope="a", batch=bid))
        assert report["routes"] == {"成功": 1} and not report["activity"]["请求次数"]
        assert report["completeness"]["onlyDisc"] == 1
        assert not (await app.db(workspace.query, cmd))["total"]
        assert before == await app.db(_original)
        await app.execute(BatchRequest(action="rollback", scope="a", batch=bid))
        assert (await app.db(workspace.query, cmd))["total"] == 1
        assert not (await app.db(enrichment.snapshot, "a", "x"))["current"]

    asyncio.run(run())


def test_album_signal_scoped_and_consistent(tmp_path):
    c = catalog.Catalog(tmp_path)

    def setup(db):
        seed(db, albumId="album")
        for scope, number in (("a", "1"), ("b", "2")):
            catalog._put(
                db,
                scope,
                "other",
                "getSong",
                dict(SONG, albumId="album", discNumber=number),
            )

    c.run(setup)
    assert not c.run(field_policy.multi_albums, "a")
    assert c.run(field_policy.multi_albums, "b") == ["album"]
    c.run(
        catalog._put,
        "a",
        "other",
        "getSong",
        dict(SONG, albumId="album", discNumber="１／２"),
    )
    assert c.run(field_policy.multi_albums, "a") == ["album"]
    cmd = BatchRequest(action="preview", scope="a", auto=True, ids=["x"])
    assert c.run(batch_store.plan, cmd)["pending"] == 1


@pytest.mark.parametrize("disc", ["1", ""])
def test_disc_is_opportunistic_and_never_retried(tmp_path, monkeypatch, disc):
    app = _service(tmp_path)
    calls = []

    async def candidates(cmd, snap, prefs, **kwargs):
        calls.append(kwargs["targets"])
        return (
            [dict(SONG, id="q", source="qq", release="rel", discNumber=disc)],
            {"mb": "source_cooling"},
            None,
        )

    monkeypatch.setattr(app.online, "candidates", candidates)

    async def run():
        await app.db(lambda db: seed(db, year=""))
        cmd = BatchRequest(action="preview", scope="a", auto=True)
        plan = await app.execute(cmd)
        created = await app.execute(
            cmd.model_copy(update={"action": "start", "token": plan["token"]})
        )
        await app.job
        result = await app.execute(
            BatchRequest(action="report", scope="a", batch=created["batch"])
        )
        assert calls == [{"year"}]
        assert (
            result["routes"] == {"成功": 1} and not result["diagnostics"]["scheduled"]
        )
        s = await app.db(enrichment.snapshot, "a", "x")
        assert s["local"].get("discNumber", "") == disc
        assert s["local"]["year"] == "2001"

    asyncio.run(run())
