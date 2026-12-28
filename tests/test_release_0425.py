"""专辑封面共享只使用合成的纯色图片和临时资料库。"""

import asyncio
import json

import pytest
from test_release_042 import _service
from test_release_049 import _image

from zmusic import album_match, catalog, enrichment, online, workspace
from zmusic.batch import BatchRequest
from zmusic.settings import Failure

ART = _image(128, "red", "PNG")["coverArt"]
OTHER = _image(128, "blue", "PNG")["coverArt"]


def _seed(db, sid, scope="a", art=None, **overrides):
    song = {
        "title": "歌曲" + sid,
        "artist": "周杰伦",
        "album": "依然范特西",
        "albumId": "abc",
        "year": "2006",
    }
    song.update(overrides)
    catalog._put(db, scope, sid, "getSong", song, sid)
    catalog._put(db, scope, sid, "原曲", dict(song, preview=art))
    catalog._put(db, scope, sid, "资源", {"直连 getCoverArt": "无资源"})


def _save(db, sid="0", decision="确认", art=ART):
    snap = enrichment.snapshot(db, "a", sid)
    cmd = online.Request(
        action="save", scope="a", sid=sid, version=snap["version"], fields=["coverArt"]
    )
    return enrichment.commit(
        db, cmd, {"id": "art", "source": "qq", "blocked": {}, "coverArt": art}, decision
    )


def _pending(db):
    db.execute(
        "INSERT INTO batches(scope,state,stamp,options) VALUES('a','完成',1,'{}')"
    )
    for n in range(5):
        sid = str(n)
        _seed(db, sid)
        s = enrichment.snapshot(db, "a", sid)
        fields = ["coverArt", "year"] if n == 2 else ["coverArt"]
        db.execute(
            """INSERT INTO batch_items(batch,track,state,version,signature,fields,title)
        VALUES(1,?,'待复核',?,'sig',?,?)""",
            (s["track"], s["version"], json.dumps(fields), sid),
        )


def test_five_songs_one_save_and_linked_undo(tmp_path):
    c = _service(tmp_path).library.catalog
    c.run(_pending)
    c.run(_seed, "other", "b")
    assert c.run(workspace.overview, "a")["metrics"][3] == 5
    assert len(c.run(c.overview, "a", "依然", "coverArt", False, 1, "", True)) == 5
    assert c.run(_save)["coverSynced"] == 4
    assert not c.run(c.overview, "a", "依然", "coverArt", False, 1, "", True)
    assert c.run(workspace.overview, "a")["metrics"][3] == 1
    assert (
        c.run(
            lambda db: db.execute("SELECT count(*) FROM online_resources").fetchone()[0]
        )
        == 1
    )
    assert c.run(
        lambda db: json.loads(
            db.execute("SELECT remaining FROM batch_items WHERE title='2'").fetchone()[
                0
            ]
        )
    ) == ["year"]
    assert not c.run(enrichment.snapshot, "b", "other")["current"]
    for n in range(1, 5):
        s = c.run(enrichment.snapshot, "a", str(n))
        assert (
            s["local"]["coverArt"] == ART and "同专辑继承" in s["origins"]["coverArt"]
        )
    c.run(_save, "1", "锁定")
    c.run(_save, "2", "确认", OTHER)
    assert c.run(_save, "0", "撤销")["coverReverted"] == 2
    assert c.run(enrichment.snapshot, "a", "2")["local"]["coverArt"] == OTHER
    assert c.run(enrichment.snapshot, "a", "1")["local"]["coverArt"] == ART
    assert c.run(workspace.overview, "a")["metrics"][3] == 4


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"albumId": "other"}, 0),
        ({"album": "依然范特西 豪华版"}, 0),
        ({"year": "2010"}, 0),
        ({"albumArtist": "另一位"}, 0),
        ({"art": OTHER}, 0),
        ({}, 1),
    ],
)
def test_edition_and_conflict(tmp_path, changes, expected):
    c = _service(tmp_path).library.catalog
    c.run(lambda db: _seed(db, "0", albumArtist="周杰伦"))
    c.run(lambda db: _seed(db, "1", **changes))
    if "art" in changes:
        c.run(_seed, "2")
    assert c.run(_save)["coverSynced"] == expected


@pytest.mark.parametrize(
    "extra,expected",
    [({}, 0), ({"year": "2006"}, 1), ({"path": "music/专辑/a.flac"}, 1)],
)
def test_no_id_requires_corroboration(tmp_path, extra, expected):
    c = _service(tmp_path).library.catalog
    for sid in ("0", "1", "2"):
        c.run(
            lambda db, sid=sid: _seed(
                db,
                sid,
                artist="其他" if sid == "2" else "周杰伦",
                **dict({"albumId": "0", "year": ""}, **extra),
            )
        )
    assert c.run(_save)["coverSynced"] == expected


def test_protected_and_existing(tmp_path):
    c = _service(tmp_path).library.catalog
    for i in range(5):
        c.run(_seed, str(i))
    c.run(_save, "1", "拒绝")
    c.run(_save, "2", "锁定")
    c.run(_seed, "3", "a", ART)
    c.run(lambda db: _seed(db, "4", coverArt="unavailable-id"))
    assert c.run(_save)["coverSynced"] == 1
    for sid in "123":
        assert not c.run(enrichment.snapshot, "a", sid)["current"]
    assert c.run(enrichment.snapshot, "a", "4")["local"]["coverArt"] == ART


@pytest.mark.parametrize("mode", ["strict", "smart"])
def test_batch_local_only_and_rollback(tmp_path, monkeypatch, mode):
    app = _service(tmp_path)
    c = app.library.catalog
    c.run(_seed, "0")
    c.run(_save)
    c.run(_seed, "1")
    c.run(
        enrichment.preferences,
        online.Request(action="configure", source="qq", enabled=True),
    )

    async def fail(*args, **kwargs):
        pytest.fail("本地命中不应联网")

    monkeypatch.setattr(app.online, "candidates", fail)

    async def flow():
        cmd = BatchRequest(
            action="preview",
            scope="a",
            auto=True,
            ids=["1"],
            fields=["coverArt"],
            mode=mode,
        )
        p = await app.execute(cmd)
        bid = (
            await app.execute(
                cmd.model_copy(update={"action": "start", "token": p["token"]})
            )
        )["batch"]
        await app.job
        assert c.run(enrichment.snapshot, "a", "1")["local"]["coverArt"] == ART
        assert (
            await app.execute(BatchRequest(action="rollback", scope="a", batch=bid))
        )["changed"] == 1
        assert not c.run(enrichment.snapshot, "a", "1")["current"]
        assert c.run(enrichment.snapshot, "a", "0")["local"]["coverArt"] == ART

    asyncio.run(flow())


def test_stale_and_atomic(tmp_path, monkeypatch):
    c = _service(tmp_path).library.catalog
    for i in range(3):
        c.run(_seed, str(i))
    orig = album_match.Book.select

    def interrupted(book, snap, *args, **kw):
        if snap["sid"] == "2":
            raise Failure(409, "selection_changed")
        return orig(book, snap, *args, **kw)

    monkeypatch.setattr(album_match.Book, "select", interrupted)
    with pytest.raises(Failure):
        c.run(_save)
    assert not c.run(enrichment.snapshot, "a", "0")["current"]
    assert not c.run(enrichment.snapshot, "a", "1")["current"]


def test_review_save_and_undo_from_inbox(tmp_path):
    app = _service(tmp_path)
    c = app.library.catalog
    c.run(_pending)
    c.run(
        enrichment.preferences,
        online.Request(action="configure", source="qq", enabled=True),
    )

    async def flow():
        state = c.run(enrichment.snapshot, "a", "0")
        cmd = online.Request(
            action="save",
            scope="a",
            sid="0",
            fields=["coverArt"],
            batch=1,
            version=state["version"],
        )
        preview = app.online._preview(
            cmd,
            state,
            [{"source": "qq", "blocked": {}, "id": "cover", "coverArt": ART}],
            {},
            [],
        )
        saved = await app.online.execute(
            cmd.model_copy(update={"token": preview["token"]})
        )
        assert saved["coverSynced"] == 4
        assert c.run(workspace.overview, "a")["metrics"][3] == 1
        undone = await app.online.execute(
            cmd.model_copy(update={"action": "undo", "version": saved["version"]})
        )
        assert undone["coverReverted"] == 4
        assert c.run(workspace.overview, "a")["metrics"][3] == 5

    asyncio.run(flow())


def test_single_auto_local_only(tmp_path, monkeypatch):
    app = _service(tmp_path)
    c = app.library.catalog
    c.run(_seed, "0")
    c.run(_save)
    c.run(_seed, "1")

    async def fail(*args, **kwargs):
        pytest.fail("本地已满足目标")

    monkeypatch.setattr(app.online, "candidates", fail)
    state = c.run(enrichment.snapshot, "a", "1")
    cmd = online.Request(
        action="search", scope="a", sid="1", auto=True, version=state["version"]
    )
    result = asyncio.run(app.online.execute(cmd))
    assert result["adopted"] == ["coverArt"]
    assert result["state"]["local"]["coverArt"] == ART


def test_stale_donor_during_search(tmp_path, monkeypatch):
    app = _service(tmp_path)
    c = app.library.catalog
    c.run(_seed, "0")
    c.run(_save)
    c.run(_seed, "1")
    c.run(
        enrichment.preferences,
        online.Request(action="configure", source="qq", enabled=True),
    )

    async def change(*args, **kwargs):
        assert kwargs["skip_cover"]
        c.run(_save, "0", "撤销")
        return [], {}, []

    monkeypatch.setattr(app.online, "candidates", change)
    state = c.run(enrichment.snapshot, "a", "1")
    cmd = online.Request(
        action="search", scope="a", sid="1", auto=True, version=state["version"]
    )
    with pytest.raises(Failure) as exc:
        asyncio.run(app.online.execute(cmd))
    assert exc.value.code == "selection_changed"
    assert not c.run(enrichment.snapshot, "a", "1")["current"]


def test_no_circular_evidence_or_cross_artist(tmp_path):
    c = _service(tmp_path).library.catalog
    for sid in "012":
        c.run(_seed, sid)
    c.run(_save, "0", "自动")
    c.run(_save, "1", "自动")

    def choose(db):
        snap = enrichment.snapshot(db, "a", "2")
        return album_match.Book(db, "a").select(snap, ["coverArt"])

    assert not c.run(choose)
    c.run(lambda db: _seed(db, "2", artist="其他"))
    assert c.run(_save)["coverSynced"] == 0
