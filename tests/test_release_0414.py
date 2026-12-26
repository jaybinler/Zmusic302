"""v0.4.14 仅用合成证据验证重放、录音与发行隔离。"""

import copy
import json

import pytest

from zmusic import recognition, validation

RID = "26dd5d8a-c396-4fd5-a757-3631f4af39ea"
REL = "2ccb711c-c99f-45db-b924-d215b06486a6"
OTHER = "5fd69792-0d07-4d05-8773-744d66daea36"
LOCAL = dict(
    title="测试曲",
    album="首张",
    year="2008",
    artist="歌手",
    duration="220",
    missing=["discNumber"],
    manual=[],
)
ROW = dict(
    title="测试曲",
    album="首张",
    year="2008",
    artist="歌手",
    duration="220",
    discNumber="1",
    track="3",
    id=RID,
    release=REL,
    source="acoustid",
    similarity=0.96,
    via="print",
)


def replay_rows(rows, local=LOCAL, **result):
    """用旧格式的证据模拟历史任务，不读写真实资料库。"""
    sample = dict(
        track=1,
        album="a",
        local=local,
        targets=["discNumber"],
        old=[],
        ids={},
        reuse={},
        reason="无候选",
    )
    bundle = dict(
        samples=[dict(sample=sample, result=dict(byPrint=rows, **result))], albums={}
    )
    before = copy.deepcopy(bundle)
    view = validation.replay(**bundle)
    assert bundle == before
    assert view == validation.replay(**json.loads(json.dumps(bundle)))
    return view


@pytest.mark.parametrize(
    "field,a,b",
    [
        ("album", "十一月的歌", "11月的歌"),
        ("album", "冬.阳", "冬‧阳"),
        ("album", "合集 2001–2005", "合集 2001-2005"),
        ("title", "Aventura [Album Mix ]", "Aventúra (album mix)"),
        ("title", "乐曲朋友版 (朋友版)", "乐曲（朋友版）"),
    ],
)
def test_compare_preserves_input(field, a, b):
    view = replay_rows(
        [dict(ROW, **{field: b}, rejected="旧拒绝")],
        dict(LOCAL, **{field: a}),
        metrics=dict(queries=1, hits=1, release=0),
    )
    item = view["items"][0]
    assert item["gained"] == ["discNumber"]
    assert item["metrics"]["release"] == 1
    assert item["ranking"][0]["values"][field] == b
    assert item["local"][field] == a


@pytest.mark.parametrize(
    "changes",
    [
        dict(title="测试曲 Live"),
        dict(title="测试曲 (国语版)"),
        dict(title="其他曲"),
        dict(artist="其他歌手"),
        dict(duration="223"),
        dict(similarity=0.899),
        dict(edition="remix"),
        dict(id="invalid"),
    ],
)
def test_recording_blocks(changes):
    it = replay_rows([dict(ROW, **changes)])["items"][0]
    assert not it["diagnostic"]["recordings"] and not it["gained"]


@pytest.mark.parametrize(
    "changes",
    [dict(album="另一个"), dict(year="2007"), dict(release=""), dict(track="8")],
)
def test_recording_separate_from_release(changes):
    it = replay_rows([dict(ROW, **changes)], dict(LOCAL, track="3"))["items"][0]
    assert it["diagnostic"]["recordings"] == 1 and not it["gained"]


def test_duplicate_and_ambiguous_editions():
    a = dict(ROW, album="合集 2001-2005")
    b = dict(a, release=OTHER, album="合集 2001–2005")
    view = replay_rows(
        [a, b, a],
        dict(LOCAL, album=a["album"]),
        metrics=dict(queries=1, hits=1, release=1),
    )
    it = view["items"][0]
    assert it["diagnostic"]["releases"] == 2 and len(it["ranking"]) == 2
    assert it["diagnostic"]["hints"] == {"discNumber": "1"}
    assert view["report"]["stats"]["release"] == 0 and not it["gained"]
    assert view["report"]["rates"]["录音确认"] == [1, 1, 100]
    assert view["report"]["writes"] == 0
    assert "测试曲" not in json.dumps(view["report"], ensure_ascii=False)


@pytest.mark.parametrize(
    "changes",
    [dict(discNumber="0"), dict(discNumber="2"), dict(discNumber=""), dict(id=OTHER)],
)
def test_no_disc_guess(changes):
    it = replay_rows([ROW, dict(ROW, release=OTHER, **changes)])["items"][0]
    assert not it["diagnostic"]["hints"] and not it["gained"]


def test_protected_and_cached():
    view = replay_rows(
        [ROW, dict(ROW, release=OTHER)],
        dict(LOCAL, manual=["discNumber"]),
        metrics={"cache": 1},
    )
    assert not view["items"][0]["diagnostic"]["hints"]
    assert view["report"]["rates"]["录音确认"] == [0, 0, None]
    assert not view["items"][0]["gained"]


def test_ot_and_alias_guard():
    local = dict(LOCAL, title="测试曲 OT: 原曲")
    assert recognition.classify(local, [ROW], {})[0]["rejected"]
    assert "rejected" not in recognition.classify(local, [ROW], {"recording": RID})[0]
    assert recognition.album_title("测试曲 OT: 原曲 Live").endswith("Live")
    duet = dict(ROW, artist="歌手 & 另一人")
    assert recognition.classify(LOCAL, [ROW, duet], {})[-1]["rejected"]


@pytest.mark.parametrize(
    "status,expected",
    [
        ("缺少元数据", "指纹命中但缺少元数据"),
        ("查询无结果", "指纹未命中"),
    ],
)
def test_cached_empty_lookup(status, expected):
    view = replay_rows([], status=status, metrics={"cache": 1})
    assert view["items"][0]["status"] == expected
    assert view["report"]["rates"]["发行确定"] == [0, 0, None]


def test_pending_failure_does_not_count_as_miss():
    view = replay_rows([], status="source_rate", metrics={"queries": 1}, pending=True)
    assert view["items"][0]["status"] == "source_rate"
    assert "指纹未命中" not in view["report"]["fieldReasons"]


def album_fixture():
    """构造两碟四首，摘要轨号与分碟编号不同。"""
    songs = {
        str(i): dict(
            title=f"曲{i}", artist="歌手", album="首张", duration="220", track=str(i)
        )
        for i in range(1, 5)
    }
    rows = [dict(title="首张", source="qq", id="ALB", year="2008")]
    for i, s in enumerate(songs.values()):
        rows.append(
            dict(s, id=str(i + 1), discNumber=str(i // 2 + 1), track=str(i % 2 + 1))
        )
    return songs, rows


def test_continuous_requires_complete_unique_order():
    songs, rows = album_fixture()
    assert validation._continuous_order(songs, rows)["3"]["discNumber"] == "2"
    assert not validation._continuous_order(songs, rows[:2] + rows[3:])
    assert not validation._continuous_order(songs, rows + [rows[-1]])
    assert not validation._continuous_order(
        songs, rows[:-1] + [dict(rows[-1], duration="300")]
    )


def test_disc_layout_conflict_only_blocks_disc():
    songs, rows = album_fixture()
    single = [dict(rows[0], id="other")] + [
        dict(r, track=str(i), discNumber="1") for i, r in enumerate(rows[1:], 1)
    ]
    local = dict(songs["3"], missing=["discNumber", "year"], manual=[])
    sample = dict(
        track=3,
        album="a",
        local=local,
        targets=local["missing"],
        old=[],
        ids={},
        reuse={},
        reason="无候选",
    )
    data = validation.replay(
        [dict(sample=sample, result={"status": "已查询"})],
        dict(a=dict(songs=songs, record=dict(items=[rows, single]))),
    )
    final = data["items"][0]["stages"][-1]
    assert final["values"] == {"year": "2008"}
    assert final["reasons"]["discNumber"] == "分碟与连续编号冲突"


def test_summary_order_needs_independent_anchors():
    songs, rows = album_fixture()
    for s in songs.values():
        s["track"] = "91"
    notes = {}
    assert not validation._album_rows(songs, rows, {"1": {}}, notes)
    assert not validation._album_rows(songs, rows, {"1": {}, "2": {}}, notes)
    peers = {t: dict(LOCAL, title=songs[t]["title"]) for t in ("1", "2")}
    assert len(validation._album_rows(songs, rows, peers, notes)) == 4
    assert notes["weakTracks"] == 4 and songs["1"]["track"] == "91"
    assert not validation._album_rows(songs, rows, {**peers, "3": {"track": "32"}}, {})
    assert not validation._album_rows(
        songs, rows, {**peers, "2": dict(peers["2"], manual=["track"])}, {}
    )
