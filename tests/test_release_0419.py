"""模拟冻结证据，核验联合回放及目录推断边界。"""

import copy

import pytest
from test_release_0414 import REL, RID
from test_release_0417 import _album

from zmusic import album_inheritance as inheritance
from zmusic import directory_evidence, directory_match, trial_peers, validation


def test_four_branches():
    samples, albums = _album()
    g = albums["a"]
    peers = {t: s for t, s in g["songs"].items() if int(t) > 3}
    g["record"]["peerEvidence"] = dict(version=2, complete=True, songs=peers)
    for e in samples:
        e["result"]["directory"] = dict(
            root="r",
            group="g",
            level=2,
            album="首张",
            artist="歌手",
            title=e["sample"]["local"]["title"],
        )
    frozen = copy.deepcopy((samples, albums))
    result = validation.replay(samples, albums)
    report = result["report"]
    assert report["stats"]["peerConflict"] == 0
    assert report["writes"] == 0
    assert report["algorithm"] == "0.4.34.2"
    assert list(report["combinations"]) == ["原始", "仅目录", "仅同专", "联合"]
    assert report["combinations"]["联合"]["values"] == report["steps"][-1]["values"]
    assert (samples, albums) == frozen
    assert validation.replay(samples, albums) == result


def test_ignore_only_protected_neighbor():
    _, albums = _album()
    group = albums["a"]
    for row in group["record"]["items"][0][1:]:
        row.update(artist="歌手", duration="220")
    snaps = {"6": dict(manual=["discNumber", "year"], discNumber="9", year="1990")}
    group["songs"]["6"].update(year="1990", discNumber="9")
    assert not list(directory_match._aligned(group, "1", snaps, True))
    assert list(directory_match._aligned(group, "1", snaps))
    snaps["6"]["manual"] = []
    assert not list(directory_match._aligned(group, "1", snaps))


@pytest.mark.parametrize(
    "origin,locked,expected",
    [
        ("内部修正", False, "内部修正"),
        ("自动 · 平台", False, "自动补全"),
        ("自动 · 平台", True, "锁定"),
        ("", False, "人工"),
    ],
)
def test_reason(origin, locked, expected):
    assert (
        trial_peers._origin(
            dict(
                origins={"year": origin},
                locked=["year"] if locked else [],
                local=dict(manual=["year"]),
            ),
            "year",
        )
        == expected
    )


def fixture():
    directory = dict(album="唱片", title="情歌", artist="甲")
    fields = ["album", "albumArtist", "year", "coverArt", "lyrics", "discNumber"]
    local = dict(title="情歌", artist="甲", duration="240", manual=[], missing=fields)
    song = dict(
        directory,
        artist="甲 / 乙",
        track="10",
        duration="240",
        source="qq",
        id="qq1",
        release="q",
    )
    sample = dict(
        local=local,
        old=[dict(song, source="netease", id="n1", release="n", artist="乙 / 甲")],
    )
    fp = dict(
        song,
        similarity=0.98,
        source="acoustid",
        id=RID,
        release=REL,
        albumArtist="甲",
        year="2006",
    )
    result = dict(directory=directory, byPrint=[fp])
    head = dict(source="qq", id="q", title="唱片", albumArtist="甲", year="2006")
    group = dict(record=dict(items=[[head, song]]))
    members = []
    for i in ("2", "3"):
        values = dict(coverArt="abcdef012345")
        proof = dict(source="netease", id=i, release="n", values=values)
        entry = dict(
            sample=dict(album="a", local=dict(album="唱片", title="歌" + i)),
            result=dict(directory=directory, resourceProof=proof),
        )
        members.append(
            (
                entry,
                dict(
                    diagnostic=dict(
                        resourceSource="netease", resourceRelease="n", supplement=values
                    )
                ),
            )
        )
    item = dict(
        stages=[
            dict(values={}),
            dict(
                values={},
                reasons=dict.fromkeys(fields, "缺少证据"),
                sources={},
                conflicts=[],
            ),
        ],
        diagnostic=dict(supplement={}, hints={}),
    )
    return sample, result, item, group, members


@pytest.mark.parametrize(
    "case",
    [
        "ok",
        "mixed",
        "release",
        "duet",
        "live",
        "time",
        "track",
        "locked",
        "manual",
        "digest",
        "duplicate",
        "wrong_title",
        "bad_id",
        "conflict_id",
    ],
)
def test_missing_album(case):
    s, r, item, g, m = fixture()
    fp = r["byPrint"][0]
    if case == "bad_id":
        fp["id"] = "bad"
    if case == "conflict_id":
        r["ids"] = {"a": {"recording": RID}, "b": {"recording": REL}}
    if case == "mixed":
        r["directory"]["albumGroups"] = 2
    if case == "release":
        m[0][0]["result"]["resourceProof"]["release"] = "other"
    if case == "duet":
        fp["artist"] = "甲"
    if case == "live":
        fp["edition"] = "Live"
    if case == "time":
        fp["duration"] = "245"
    if case == "track":
        fp["track"] = "11"
    if case == "locked":
        r["directory"]["blocked"] = ["year"]
    if case == "manual":
        s["local"]["manual"] = ["album"]
    if case == "digest":
        m[0][0]["result"]["resourceProof"]["values"]["coverArt"] = "aaaaaaaaaaaa"
    if case == "duplicate":
        m[1] = m[0]
    if case == "wrong_title":
        r["directory"]["title"] = "别的歌"
    inheritance.inherit(s, r, item, g, m)
    expected = (
        dict(album="唱片", year="2006", albumArtist="甲", coverArt="abcdef012345")
        if case in ("ok", "locked", "digest")
        else {}
    )
    if case == "locked":
        expected.pop("year")
    if case == "digest":
        expected.pop("coverArt")
    assert item["stages"][-1]["values"] == expected


def test_label_warning_requires_two_sources():
    local = dict(title="歌甲", artist="甲", album="唱片", duration="228")
    other = dict(
        local, title="歌乙", track="6", id="r", similarity=0.97, duration="226"
    )
    tables = [
        [dict(title="唱片", source=src), dict(local, duration="251"), other]
        for src in ("netease", "qq")
    ]
    g = dict(record=dict(items=tables))
    assert inheritance.label_review(local, {}, [other], g)
    tables.pop()
    assert not inheritance.label_review(local, {}, [other], g)


def test_guard_reuse_and_report_interaction():
    samples, albums = _album()
    sample = samples[0]["sample"]
    sample["reuse"] = {"discNumber": {"source": "测试", "discNumber": "1"}}
    samples[0]["result"]["directory"] = dict(error="测试", blocked=["discNumber"])
    result = validation.replay(samples, albums)
    item = result["items"][0]
    assert "discNumber" not in item["stages"][-1]["values"]
    assert "仅同专" in item["diagnostic"]["interaction"]
    assert result["report"]["delta418"]["lost"] == 1
    assert sample["local"]["manual"] == []


def test_safe_title():
    def parse(file):
        return directory_evidence.parse(["甲", file], {"artist": "甲"}, "scope", "root")

    assert parse("可以吗？.mp3")["title"] == "可以吗"
    assert parse("歌曲 - 现场 - 甲.mp3")["title"] == "歌曲 - 现场"
    assert "error" in parse("歌曲？token=123.mp3")
