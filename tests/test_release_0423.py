"""v0.4.23 仅使用合成曲目、纯色图片及隔离资料库。"""

import asyncio
import json
from collections import Counter, defaultdict

import pytest
from test_release_042 import _service
from test_release_043 import _legacy
from test_release_049 import _image

from zmusic import (
    album_match,
    catalog,
    domestic,
    enrichment,
    evidence,
    fill_stats,
    matching,
    online,
    rescore,
    song_keys,
)
from zmusic.batch import BatchRequest

LOCAL = dict(
    title="样本",
    artist="甲乙",
    album="测试专辑",
    duration="180",
    missing=["lyrics", "coverArt", "year", "albumArtist"],
    manual=[],
)
ROW = dict(
    title="樣本",
    artist="甲乙",
    album="測試專輯",
    duration="181",
    source="qq",
    release="r",
    id="1",
)
TEXT = "[00:01.00]测试行一\n[01:22.00]测试行二"


def choose(local, *rows):
    return rescore.decide(local, rescore.rank(local, rows), local["missing"], "smart")


@pytest.mark.parametrize(
    "artist,title,credit",
    [
        ("甲乙 / 丙丁", "樣本 (Feat. 丙丁)", "甲乙"),
        ("甲乙 Ft. 丙丁", "樣本", "丙丁 & 甲乙"),
        ("甲乙 Featuring 丙丁", "樣本", "甲乙、丙丁"),
        ("甲乙（Test Artist）", "樣本", "Test Artist"),
        ("Renée", "樣本", "Renee"),
    ],
)
def test_proven_credits(artist, title, credit):
    local = dict(LOCAL, artist=artist)
    row = dict(ROW, title=title, artist=credit, lyrics=TEXT)
    picked, _ = choose(local, row)
    assert picked["lyrics"]["artist"] == credit and picked["lyrics"]["title"] == title
    assert not choose(local, dict(row, duration="184"))[0]
    assert not choose(local, dict(row, title=title + " Live"))[0]


@pytest.mark.parametrize(
    "bad", ["甲乙", "甲乙 ft. 另一人", "甲乙 Remix", "甲乙（现场）"]
)
def test_no_guest_dropping(bad):
    assert not choose(
        dict(LOCAL, artist="甲乙 / 丙丁"), dict(ROW, artist=bad, lyrics=TEXT)
    )[0]


def test_bilingual_names_require_anchor():
    local = dict(LOCAL, artist="甲乙 (Test Artist)")
    for other in (dict(album="同名其他专辑"), dict(duration=""), dict(edition="Live")):
        assert not choose(local, dict(ROW, artist="Test Artist", lyrics=TEXT, **other))[
            0
        ]
    assert not choose(LOCAL, dict(ROW, artist="Test Artist", lyrics=TEXT))[0]
    assert not song_keys.alternative("secret?token=1", "甲 / 乙")


@pytest.mark.parametrize(
    "text,reason",
    [
        ("[00:00]纯音乐，请欣赏", "纯音乐"),
        ("[00:00]暂无歌词", "暂无歌词"),
        ("[offset:0010]\n" + TEXT, "时间轴异常"),
        ("[00:00]重复\n" * 6, "歌词整段重复"),
        ("[03:03]越界", "歌词时长不符或未知"),
    ],
)
def test_bad_lyrics(text, reason):
    row = dict(ROW, lyrics=text)
    assert matching.assess(LOCAL, row)["blocked"]["lyrics"] == reason
    assert "lyrics" not in choose(LOCAL, row)[0]


def test_instrumental_and_equivalent_lyrics():
    assert choose(LOCAL, dict(ROW, instrumental=True))[1]["lyrics"] == "纯音乐"
    selected, _ = choose(
        LOCAL,
        dict(ROW, lyrics=TEXT),
        dict(ROW, source="lrc", duration="180", lyrics=TEXT.replace(".00]", ".000]")),
    )
    assert selected["lyrics"]["source"] == "lrc"
    assert (
        "lyrics"
        not in choose(
            LOCAL,
            dict(ROW, lyrics=TEXT),
            dict(ROW, source="lrc", lyrics=TEXT.replace("01.00", "03.00")),
        )[0]
    )


def test_fallback_search_is_bounded(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def read(cmd, src, query):
        calls.append(query)
        if len(calls) == 1:
            return []
        return [dict(ROW, artist="甲乙", title="样本 (feat. 丙丁)", lyrics=TEXT)]

    monkeypatch.setattr(app.online, "_read", read)

    async def flow():
        local = dict(LOCAL, artist="甲乙 / 丙丁")
        rows, errors, _ = await app.online.candidates(
            online.Request(action="search", scope="a", auto=True),
            {"local": local},
            {"qq": (True, 5)},
            batch=True,
            targets=["lyrics"],
            mode="smart",
        )
        assert not errors and "lyrics" in choose(local, *rows)[0]
        assert calls[:2] == ["样本 甲乙 / 丙丁", "样本 甲乙"] and len(calls) == 3

    asyncio.run(flow())


@pytest.mark.parametrize(
    "duplicate,conflict,cached",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (False, False, True),
    ],
)
def test_release_evidence(tmp_path, duplicate, conflict, cached):
    c = _service(tmp_path).library.catalog

    def seed(db):
        _legacy(db, 3)
        for n in range(3):
            row = dict(ROW, id="0" if duplicate else str(n))
            if cached and n == 1:
                row = rescore.rank(LOCAL, [row])[0]
                albums = {
                    ("qq", "r", ROW["album"]): dict(
                        year="2009", albumArtist="合辑署名", checked=True
                    )
                }
                asyncio.run(
                    online.Online._album_data(
                        None, None, LOCAL, [row], {}, ["year"], albums, {}
                    )
                )
                assert row["year"] == "2009" and row["albumArtist"] == "合辑署名"
            elif n != 2:
                row.update(
                    year="2011" if conflict and n else "2009", albumArtist="合辑署名"
                )
            db.execute(
                "UPDATE batch_items SET candidates=? WHERE track=(SELECT id FROM tracks WHERE sid=?)",
                (json.dumps([row]), str(n)),
            )
        return evidence.credits(db, 1)

    index = c.run(seed)
    target = evidence.apply([dict(ROW, id="2")], index)[0]
    if duplicate or conflict or cached:
        assert not index and "year" not in target
    else:
        assert target["year"] == "2009" and target["albumArtist"] == "合辑署名"
        assert target["releasePeers"] == {"albumArtist": 2, "year": 2}
        assert "albumArtist" not in evidence.apply([dict(ROW, year="2020")], index)[0]
        assert "year" not in evidence.apply([dict(ROW, release="other")], index)[0]
        assert "year" not in evidence.apply([dict(ROW, edition="Deluxe")], index)[0]


def test_cover_ranking_and_conflict():
    red = dict(ROW, year="2020", coverSource="qq", **_image(150, "red", "PNG"))
    large = dict(
        ROW,
        year="2020",
        source="netease",
        coverSource="netease",
        **_image(480, "red", "PNG"),
    )
    assert choose(LOCAL, red, large)[0]["coverArt"]["coverArea"] == 480**2
    assert "coverArt" not in choose(LOCAL, red, dict(large, year="2012"))[0]
    assert "coverArt" not in choose(LOCAL, dict(red, **_image(12, "red", "PNG")))[0]
    assert (
        "coverArt"
        not in choose(dict(LOCAL, albumArtist="甲乙"), dict(red, albumArtist="其他"))[0]
    )


def test_book_visually_equivalent_art(tmp_path):
    c = _service(tmp_path).library.catalog

    def seed(db, duplicate):
        for i in range(3):
            song = dict(
                title="曲目" + str(min(i, 1) if duplicate else i),
                artist="歌手",
                album="专辑",
                albumId="abc",
            )
            catalog._put(db, "a", str(i), "getSong", song)
            if i:
                song["preview"] = _image(100 * i, "red", "PNG")["coverArt"]
            catalog._put(db, "a", str(i), "原曲", song)
            catalog._put(db, "a", str(i), "资源", {"直连 getCoverArt": "无资源"})
        return album_match.Book(db, "a").select(
            enrichment.snapshot(db, "a", "0"), ["coverArt"]
        )

    result = c.run(seed, False)["coverArt"]
    assert (
        result["coverArt"] == _image(200, "red", "PNG")["coverArt"]
        and result["peerCount"] == 2
    )
    assert not c.run(seed, True)


def test_cover_download_isolation(monkeypatch):
    calls = []

    async def cover(src, url):
        calls.append(src)
        return _image(128, "blue", "PNG")

    monkeypatch.setattr(domestic, "_cover", cover)

    async def flow():
        stats = defaultdict(Counter)
        token = fill_stats.context.set((fill_stats.ResponseCache(), stats))
        try:
            for src, release in (
                ("qq", "r"),
                ("qq", "r"),
                ("qq", "b"),
                ("netease", "r"),
            ):
                await domestic._release_cover(src, release, "fixture")
            assert calls == ["qq", "qq", "netease"] and stats["qq"]["coverHits"] == 1
        finally:
            fill_stats.context.reset(token)

    asyncio.run(flow())


def test_lyric_detail_skips_image_but_manual_reads_it(tmp_path, monkeypatch):
    app = _service(tmp_path)
    seen = []

    async def worker(q):
        if isinstance(q, dict):
            assert "_skipCover" not in q
        return [dict(ROW, lyrics=TEXT, _image="fixture")]

    async def image(src, url):
        seen.append(src)
        return _image(128, "blue", "PNG")

    monkeypatch.setattr(domestic, "_qq", worker)
    monkeypatch.setattr(domestic, "_cover", image)

    async def flow():
        await app.db(
            lambda db: db.execute("INSERT INTO online_sources VALUES('qq',1,5)")
        )
        cmd = online.Request(action="search", scope="a", auto=True)
        rows, errors, _ = await app.online.candidates(
            cmd,
            {"local": LOCAL},
            {"qq": (True, 5)},
            batch=True,
            targets=["lyrics"],
            mode="smart",
        )
        assert not seen and not errors and "lyrics" in choose(LOCAL, *rows)[0]
        assert (await app.online.resources(cmd, LOCAL, ROW))["coverArt"] and seen == [
            "qq"
        ]

    asyncio.run(flow())


def test_real_offline_release_year_and_rollback(tmp_path, monkeypatch):
    app = _service(tmp_path)

    def prepare(db):
        _legacy(db, 3)
        for n in range(3):
            r = dict(
                title="Happy Loving " + str(n),
                artist="甲",
                album="首张",
                duration="198",
                discNumber="1",
                source="qq",
                release="abc",
                id=str(n),
            )
            if n != 2:
                r.update(year="2011", albumArtist="合辑署名")
            db.execute(
                "UPDATE batch_items SET fields=?,candidates=? WHERE track=(SELECT id FROM tracks WHERE sid=?)",
                (json.dumps(["albumArtist", "year"]), json.dumps([r]), str(n)),
            )

    async def fail(*args):
        pytest.fail("offline")

    monkeypatch.setattr(app.online, "_read", fail)

    async def flow():
        await app.db(prepare)
        cmd = BatchRequest(
            action="rescore_preview",
            scope="a",
            batch=1,
            ids=["2"],
            fields=["albumArtist", "year"],
        )
        plan = await app.execute(cmd)
        assert not plan["lookups"] and plan["outcomes"] == {"全部补全": 1}
        bid = (
            await app.execute(
                cmd.model_copy(
                    update={"action": "rescore_start", "token": plan["token"]}
                )
            )
        )["batch"]
        await app.job
        snap = await app.db(enrichment.snapshot, "a", "2")
        assert (
            snap["local"]["year"] == "2011"
            and snap["local"]["albumArtist"] == "合辑署名"
        )
        assert snap["events"][0]["evidence"]["releasePeers"]["year"] == 2
        assert (
            await app.execute(BatchRequest(action="rollback", scope="a", batch=bid))
        )["changed"] == 2

    asyncio.run(flow())
