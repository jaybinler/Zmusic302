"""隔离验证同专快照、共有字段及同版封面。"""

import copy
import json

import pytest
from test_release_0411 import cmd, history, service
from test_release_0414 import LOCAL, OTHER, ROW
from test_release_043 import _legacy

from zmusic import catalog, trial_peers
from zmusic import validation as v
from zmusic.settings import Failure


def _album():
    songs = {str(i): dict(LOCAL, title=f"歌{i}", track=str(i)) for i in range(1, 7)}
    header = dict(
        source="netease", id="release", title="首张", year="2008", albumArtist="別名"
    )
    rows = [
        dict(
            source="netease",
            id=t,
            release="release",
            title=s["title"],
            artist="別名",
            album="首张",
            track=t,
            discNumber="1",
            duration="215",
        )
        for t, s in songs.items()
    ]
    # 仅前三首有指纹，整专未取得可直接采纳的歌手署名。
    samples = []
    for i in range(3):
        local = songs[str(i + 1)]
        fp = dict(
            ROW,
            title=local["title"],
            track=local["track"],
            albumArtist="歌手",
            id=ROW["id"][:-1] + str(i),
        )
        sample = dict(
            track=i + 1,
            album="a",
            local=local,
            targets=["discNumber"],
            ids={},
            reuse={},
            reason="缺失",
            old=[rows[i]],
        )
        samples.append(
            dict(
                sample=sample,
                result=dict(byPrint=[fp, dict(fp, release=OTHER, albumArtist="別名")]),
            )
        )
    return samples, {"a": dict(songs=songs, record=dict(items=[[header, *rows]]))}


def test_release_consensus_no_input_changes():
    samples, albums = _album()
    raw = copy.deepcopy((samples, albums))
    data = v.replay(samples, albums)
    assert data["report"]["stats"]["commonAdded"] == 3
    assert data["report"]["stats"]["offsetAdded"] == 3
    assert data["report"]["stats"]["versionAdded"] == 3
    assert all(i["stages"][-1]["values"] == {"discNumber": "1"} for i in data["items"])
    assert raw == (samples, albums)
    assert data == v.replay(samples, albums)


@pytest.mark.parametrize(
    "issue",
    [
        "manual",
        "version",
        "duplicate",
        "anchors",
        "year",
        "alias",
        "conflict",
        "incomplete",
    ],
)
def test_no_weak_consensus(issue):
    samples, albums = _album()
    rows = albums["a"]["record"]["items"][0]
    if issue == "manual":
        samples[0]["sample"]["local"]["manual"] = ["discNumber"]
    elif issue == "version":
        rows[1]["title"] += " (Live)"
    elif issue == "duplicate":
        rows[-1]["id"] = rows[1]["id"]
    elif issue == "anchors":
        rows.pop()
    elif issue == "year":
        rows[0]["year"] = "2009"
    elif issue == "alias":
        samples.pop()
    elif issue == "conflict":
        samples[0]["result"]["byPrint"][0]["discNumber"] = "2"
    else:
        rows[3].pop("discNumber")
    assert not v.replay(samples, albums)["report"]["stats"]["commonAdded"]


def test_common_disc_different_years():
    samples, albums = _album()
    for s in samples:
        s["sample"]["local"].pop("year")
        s["sample"]["local"]["missing"] = ["discNumber", "year"]
        s["sample"]["targets"] = ["discNumber", "year"]
        s["result"]["byPrint"][1]["year"] = "2009"
    data = v.replay(samples, albums)
    assert all(i["stages"][-1]["values"] == {"discNumber": "1"} for i in data["items"])


def test_peer_capture(tmp_path):
    svc = service(tmp_path)

    def run(db):
        _legacy(db, 3)
        db.execute("DELETE FROM batch_items WHERE track!=1")
        songs = {}
        for i in range(3):
            s = dict(
                title=f"歌{i}", album="首张", artist="甲", albumId="aa", duration="220"
            )
            songs[str(i + 1)] = dict(s, track=str(91 + i))
            for src in ("原曲", "getSong"):
                catalog._put(db, "a", str(i), src, s, identity=f"file{i}")
            db.execute(
                "UPDATE tracks SET summary=? WHERE id=?",
                (json.dumps(songs[str(i + 1)]), i + 1),
            )
        v.freeze(db, cmd("create"))
        db.execute("UPDATE trials SET state='完成'")
        db.execute("UPDATE trial_items SET result='{}'")
        rows = [dict(source="qq", id="a", title="首张", year="2008")] + [
            dict(s, track=t, discNumber="1", id=t, source="qq")
            for t, s in songs.items()
        ]
        db.execute(
            "UPDATE trial_albums SET result=?", (json.dumps(dict(items=[rows])),)
        )
        before = history(db)
        with pytest.raises(Failure):
            v.command(db, cmd("peers"))
        request = cmd("peers", consent=True)
        view = v.command(db, request)
        assert view["report"]["stats"]["peerCount"] == 2
        assert view["report"]["stats"]["peerAdded"] == 1
        assert view["items"][0]["stages"][-1]["values"] == {"year": "2008"}
        assert view == v.command(db, request)
        bundle = v.command(db, cmd("package", consent=True))
        assert v.replay(**bundle)["report"] == view["report"]
        assert before == history(db)
        group = next(iter(bundle["albums"].values()))
        peers = group["record"]["peerEvidence"]["songs"]
        assert set(peers) == {"2", "3"} and "sid" not in peers["2"]
        peers["2"] = {}
        assert not v.replay(**bundle)["report"]["stats"]["peerCount"]

    svc.lib.catalog.run(run)


def test_omit_incomplete_snapshot():
    samples, albums = _album()
    group = albums["a"]
    original = {"1": samples[0]["sample"]["local"]}
    group["record"]["peerEvidence"] = dict(version=1, songs={"2": group["songs"]["2"]})
    assert trial_peers.merge(group, original) is original


def test_cover_reuse_by_release():
    samples = []
    for i in range(3):
        local = dict(LOCAL, track="3", missing=["coverArt", "lyrics"])
        row = dict(
            ROW,
            source="qq",
            id=str(i),
            release="rel" if i < 2 else "other",
            loaded=False,
        )
        sample = dict(
            track=i + 1,
            local=local,
            targets=local["missing"],
            album="a",
            old=[row],
            ids={},
            reuse={},
            reason="资源",
        )
        result = dict(byPrint=[ROW])
        if i == 0:
            result["resourceProof"] = dict(
                id="0",
                source="qq",
                release="rel",
                values={"coverArt": "a" * 12, "lyrics": "b" * 12},
            )
        samples.append(dict(sample=sample, result=result))
    data = v.replay(samples, {})
    assert data["report"]["stats"]["coverReused"] == 1
    assert data["items"][1]["stages"][-1]["values"] == {"coverArt": "a" * 12}
    assert data["items"][1]["diagnostic"]["resourcePending"] == ["lyrics"]
    assert not data["items"][2]["stages"][-1]["values"]
