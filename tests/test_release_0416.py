"""v0.4.16 验证任务使用合成录音与隔离数据库。"""

import asyncio
import copy
import json

import pytest
from test_release_0411 import cmd, history, service
from test_release_0414 import LOCAL, OTHER, ROW
from test_release_042 import LRC, SONG
from test_release_043 import _legacy

from zmusic import (
    recognition,
    rescore,
)
from zmusic import validation as v
from zmusic import validation_evidence as evidence
from zmusic.settings import Failure


def _view(local, old, prints):
    sample = dict(
        local=local,
        old=old,
        track=1,
        targets=["discNumber", "year", "albumArtist"],
        ids={},
        reuse={},
        reason="歌手",
        album=None,
    )
    samples = [
        dict(
            sample=sample,
            result=dict(byPrint=prints, status="发行确定", metrics={"queries": 1}),
        )
    ]
    before = copy.deepcopy(samples)
    view = v.replay(samples, {})
    assert before == samples and view == v.replay(samples, {})
    return view


def _alias(**updates):
    local = dict(
        LOCAL,
        artist="甲乙",
        album="甲乙 ベスト 1998-2003",
        track="3",
        missing=["discNumber", "year", "albumArtist"],
    )
    del local["year"]
    online = dict(
        ROW,
        source="qq",
        artist="甲乙",
        album="Beta Alpha Best 1998-2003",
        id="a",
        release="b",
    )
    fp = dict(
        ROW, albumArtist="甲乙", artist="Alpha Beta", album="Beta Alpha Best 1998–2003"
    )
    fp.update(updates)
    return local, online, fp


def test_alias_summary():
    local, online, fp = _alias()
    view = _view(local, [online, online], [fp, fp])
    it = view["items"][0]
    assert it["diagnostic"]["delta"] == dict(
        added=["discNumber", "year"], changed=[], lost=[]
    )
    assert it["stages"][-1]["values"] == {"discNumber": "1", "year": "2008"}
    assert view["report"]["stats"]["fingerprintAdded"] == 0
    assert view["report"]["stats"]["release"] == 0
    assert view["report"]["stats"]["gained"] == 2
    assert "甲乙" not in json.dumps(view["report"], ensure_ascii=False)


@pytest.mark.parametrize(
    "changes",
    [
        {"artist": "Someone Else"},
        {"albumArtist": "他人"},
        {"duration": "226"},
        {"track": "2"},
        {"discNumber": "2"},
        {"discNumber": "0"},
        {"year": "2009"},
        {"release": "invalid"},
        {"album": "Beta Alpha Best 1998-2004"},
        {"similarity": 0.89},
        {"title": "测试曲 Live"},
    ],
)
def test_alias_guards(changes):
    local, online, fp = _alias(**changes)
    assert not _view(local, [online], [fp])["items"][0]["gained"]


def test_alias_conflicts_and_manual():
    local, online, fp = _alias()
    assert not _view(local, [online], [fp, dict(fp, release=OTHER)])["items"][0][
        "gained"
    ]
    assert not _view(local, [], [fp])["items"][0]["gained"]
    assert not _view(dict(local, album="甲乙 精选 1998-2003"), [online], [fp])["items"][
        0
    ]["gained"]
    assert not _view(local, [online], [{k: v for k, v in fp.items() if k != "album"}])[
        "items"
    ][0]["gained"]
    assert _view(dict(local, manual=["year"]), [online], [fp])["items"][0][
        "gained"
    ] == ["discNumber"]


def test_multi_disc_proof():
    rows = recognition.classify(LOCAL, [ROW, dict(ROW, release=OTHER)], {})
    diag = recognition.diagnosis(LOCAL, rows, ["discNumber"])
    a = dict(ROW, source="qq", release="a", id="song")

    def support(*source):
        return evidence.correlate(LOCAL, rescore.rank(LOCAL, source), rows, diag)

    assert support(a)["discNumber"] == ("1", "qq")
    assert not support(ROW, ROW)
    assert "discNumber" not in support(a, dict(a, source="netease", discNumber="2"))
    assert not support(dict(a, track="5"))
    assert not support(dict(a, sharedCredit=True))


def test_combined_shadow_then_verified():
    songs = {
        str(i): dict(LOCAL, title=f"曲{i}", track=str(80 + i)) for i in range(1, 6)
    }
    rows = [dict(title="首张", source="netease", id="a", year="2008")] + [
        dict(ROW, title=s["title"], track=t, id=t) for t, s in songs.items()
    ]
    songs["1"]["title"] += "朋友版 (朋友版)"
    rows[1]["title"] += "(朋友版)"
    notes = {}
    assert not evidence.inspect_album(songs, rows, {"1": {}}, notes)
    assert not notes["combinedAccepted"]
    assert not evidence.inspect_album(songs, rows, {"1": {}, "2": {}}, notes)
    snapshots = {t: dict(LOCAL, title=songs[t]["title"]) for t in ("1", "2")}
    assert len(evidence.inspect_album(songs, rows, snapshots, notes)) == 5
    assert notes["combinedAccepted"]
    assert not evidence.inspect_album(
        songs, rows, {**snapshots, "3": {"track": "99"}}, {}
    )
    rows[-1]["id"] = "1"
    assert not evidence.inspect_album(songs, rows, snapshots, {})


def test_offset_does_not_change_recording():
    songs = {str(i): dict(LOCAL, title=f"曲{i}", track=str(i)) for i in range(1, 7)}
    rows = [dict(title="首张", source="qq", id="ab")] + [
        dict(ROW, title=s["title"], track=t, id=t, duration="215")
        for t, s in songs.items()
    ]
    old, new, log = v.album_evidence(songs, dict(items=[rows]))
    assert not old and not new and "+5.0" in log[0]["offset"]
    rows[-1]["duration"] = "220"
    rows[-2]["duration"] = "220"
    assert "offset" not in v.album_evidence(songs, dict(items=[rows]))[2][0]


@pytest.fixture
def app(tmp_path):
    svc = service(tmp_path)

    def setup(db):
        _legacy(db, 1)
        db.execute("UPDATE tracks SET identity='file'")
        v.freeze(db, cmd("create"))
        sample = json.loads(db.execute("SELECT sample FROM trial_items").fetchone()[0])
        sample["targets"] = ["lyrics"]
        sample["local"]["track"] = "3"
        row = dict(
            SONG,
            title="Happy Loving 0",
            track="3",
            source="qq",
            release="rel",
            id="local",
            loaded=False,
        )
        sample["old"] = [row]
        db.execute("UPDATE trials SET state='完成'")
        db.execute(
            "UPDATE trial_items SET sample=?,result=?",
            (
                json.dumps(sample),
                json.dumps(
                    dict(
                        byPrint=[{**ROW, **SONG, "title": row["title"]}],
                        status="发行确定",
                    )
                ),
            ),
        )

    svc.lib.catalog.run(setup)
    return svc


def _request(**kwargs):
    return cmd(
        "resources", **{"track": 1, "consent": True, "resource_source": "qq", **kwargs}
    )


@pytest.mark.parametrize(
    "changes", [{"track": 12}, {"resource_source": "netease"}, {"consent": False}]
)
def test_resource_consent(app, changes, monkeypatch):
    monkeypatch.setattr(app.online, "resources", lambda *args: pytest.fail("不应联网"))
    with pytest.raises(Failure):
        asyncio.run(app.execute(_request(**changes)))


def test_resource_summary_only(app, monkeypatch):
    calls = []

    async def fetch(cmd, local, row):
        calls.append(row["source"])
        return dict(row, loaded=True, lyrics=LRC)

    monkeypatch.setattr(app.online, "resources", fetch)
    before = app.lib.catalog.run(history)
    view = asyncio.run(app.execute(cmd("view")))
    assert view["report"]["stats"]["resourcePending"] == 1
    result = asyncio.run(app.execute(_request()))
    assert result["report"]["stats"]["resourceQueries"] == 1
    assert result["items"][0]["gained"] == ["lyrics"]
    bundle = asyncio.run(app.execute(cmd("package", consent=True)))
    assert "第一行" not in json.dumps(bundle, ensure_ascii=False)
    assert v.replay(**bundle)["report"] == result["report"]
    assert before == app.lib.catalog.run(history)
    with pytest.raises(Failure):
        asyncio.run(app.execute(_request()))
    assert calls == ["qq"]


def test_resource_failure_can_retry(app, monkeypatch):
    async def fail(cmd, local, row):
        return dict(row, lyricError="timeout")

    monkeypatch.setattr(app.online, "resources", fail)
    with pytest.raises(Failure, match=".*"):
        asyncio.run(app.execute(_request()))
    assert (
        asyncio.run(app.execute(cmd("view")))["report"]["stats"]["resourcePending"] == 1
    )


def test_concurrent_resource_requests(app, monkeypatch):
    async def run():
        entered, finish = asyncio.Event(), asyncio.Event()

        async def fetch(cmd, local, row):
            entered.set()
            await finish.wait()
            return dict(row, lyrics=LRC)

        monkeypatch.setattr(app.online, "resources", fetch)
        first = asyncio.create_task(app.execute(_request()))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            with pytest.raises(Failure) as exc:
                await app.execute(_request())
            assert exc.value.code == "busy"
        finally:
            finish.set()
            await first

    asyncio.run(run())


@pytest.mark.parametrize("issue", ["id", "lock", "identity", "release", "title"])
def test_resource_recheck(app, monkeypatch, issue):
    async def fetch(cmd, local, row):
        if issue == "lock":
            await app.lib.sql("INSERT INTO field_locks VALUES(1,'lyrics','人工')")
        elif issue == "identity":
            await app.lib.sql("UPDATE tracks SET identity='changed'")
        else:
            row[issue] = "changed"
        return dict(row, loaded=True, lyrics=LRC)

    monkeypatch.setattr(app.online, "resources", fetch)
    with pytest.raises(Failure):
        asyncio.run(app.execute(_request()))
    assert (
        "resourceProof"
        not in asyncio.run(app.execute(cmd("package", consent=True)))["samples"][0][
            "result"
        ]
    )
