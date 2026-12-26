"""目录取证只使用虚构根目录、隔离库与模拟极音乐服务。"""

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from test_release_0411 import cmd, history, service
from test_release_0417 import _album
from test_release_043 import _legacy

from zmusic import catalog
from zmusic import directory_evidence as paths
from zmusic import directory_match as match
from zmusic import trial_directories as td
from zmusic import validation as v
from zmusic.library import _identity
from zmusic.settings import Failure


@pytest.mark.parametrize(
    "artist,album,filename,title,track",
    [
        (
            "五月天",
            "神的孩子都在跳舞",
            "垃圾車朋友版 (朋友版) - 五月天",
            "垃圾車朋友版 (朋友版)",
            None,
        ),
        (
            "五月天",
            "fly to 2023 诺亚方舟十周年线上特别版",
            "恋爱ing - 五月天",
            "恋爱ing",
            None,
        ),
        (
            "五月天",
            "步步 自选作品辑 the Best of 1999-2013",
            "恋爱ing - 五月天",
            "恋爱ing",
            None,
        ),
        (
            "五月天",
            "突然好想见到你 live in the sky",
            "恋爱ing (Live) - 五月天",
            "恋爱ing (Live)",
            None,
        ),
        ("梁静茹", "", "不想睡 OT岛呗", "不想睡 OT岛呗", None),
        ("小野丽莎", "Best.2002-2006", "09 - Naima", "Naima", "9"),
        ("周杰伦", "十一月的萧邦", "黑色毛衣", "黑色毛衣", None),
        ("歌手", "首张", "歌手 - 歌曲", "歌曲", None),
        ("歌手", "首张", "03.歌曲", "歌曲", "3"),
        ("歌手", "首张", "03 歌手 - 歌曲", "歌曲", "3"),
    ],
)
def test_formats(artist, album, filename, title, track):
    local = dict(artist=artist, title=title, album=album)
    if artist == "小野丽莎":
        local.update(artist="Lisa Ono", album="Ono Lisa Best 2002-2006")
    info = paths.parse(
        [a for a in (artist, album, filename + ".mp3") if a], local, "a", "root"
    )
    assert info["title"] == title and info["artist"] == artist
    assert info.get("album", "") == album and info.get("track") == track
    assert not info.get("year")


def test_disc_and_safety():
    local = dict(artist="歌手", album="首张", title="歌")
    info = paths.parse(
        ["私人", "歌手", "2003 - 首张 [FLAC]", "CD02", "01 歌.flac"], local, "a", "r"
    )
    assert (
        info["year"] == "2003" and info["discNumber"] == "2" and info["album"] == "首张"
    )
    assert "私人" not in str(info)
    for name in ("合集", "下载", "token=abcd", "https://example.org"):
        assert "album" not in paths.parse(["歌手", name, "歌.mp3"], local, "a", "r")
    assert paths.parse(["..", "歌.mp3"], local, "a", "r").get("error")


def test_root_learning():
    local = dict(artist="歌手", album="首张", title="歌")
    info = paths.parse(["歌手", "首张", "歌.mp3"], local, "a", "r")
    entries = [
        dict(
            sample=dict(local=local, identity=str(i)),
            result=dict(directory=dict(info, anchor=True)),
        )
        for i in range(5)
    ]
    assert not paths.learn(entries[:4] * 2)
    assert list(paths.learn(entries).values()) == [["歌手", "专辑"]]
    entries[0]["result"]["directory"]["anchor"] = False
    assert not paths.learn(entries)


@pytest.mark.parametrize("change", ["none", "same_album", "same_track", "same_year"])
def test_group_edition(change):
    samples, albums = _album()
    # 隔离发行分组，避免三条录音同时跨过跨语种署名门槛。
    for track in albums["a"]["record"]["items"][0][1:]:
        track["artist"] = "歌手"
    extra = dict(
        samples[0]["result"]["byPrint"][0],
        album="其他",
        year="2010",
        track="8",
        release="2e4848cd-1f21-4d42-b5e0-b9dadfd56b7a",
    )
    if change != "none":
        k = change.split("_")[1]
        extra[k] = samples[0]["sample"]["local"][k]
    samples[0]["result"]["byPrint"].append(extra)
    data = v.replay(samples, albums)
    assert data["report"]["stats"]["grouped"] == (1 if change == "none" else 0)


@pytest.mark.parametrize(
    "issue", ["none", "duration", "track", "disc", "artist", "missing"]
)
def test_only_complete_layout(issue):
    a = [dict(source="netease", title="唱片", year="2003", albumArtist="甲")]
    b = [dict(a[0], source="qq")]
    for i in range(6):
        a.append(
            dict(
                id=str(i),
                title="歌" + str(i),
                artist="甲",
                duration="210",
                track=str(i % 3 + 1),
                discNumber=str(i // 3 + 1),
            )
        )
        b.append(
            dict(a[-1], track=str(i + 1), discNumber=str(i // 3) if i >= 3 else "")
        )
    if issue == "missing":
        b.pop()
    elif issue != "none":
        key, value = {
            "duration": ("duration", "213"),
            "track": ("track", "3"),
            "disc": ("discNumber", "2"),
            "artist": ("artist", "乙"),
        }[issue]
        b[4][key] = value
    b[1:] = reversed(b[1:])
    raw = copy.deepcopy([a, b])
    assert bool(match._layout([a, b], {"album": "唱片"})) == (issue == "none")
    assert [a, b] == raw


@pytest.fixture
def app(tmp_path, monkeypatch):
    svc = service(tmp_path)
    song = dict(id="0", size=1234, path="/private/甲/首张/Happy Loving 0.mp3")

    def setup(db):
        _legacy(db, 1)
        db.execute("UPDATE tracks SET identity=?", (_identity(song),))
        v.freeze(db, cmd("create"))
        db.execute("UPDATE trials SET state='完成'")
        db.execute("UPDATE trial_items SET result='{}'")

    svc.lib.catalog.run(setup)
    cfg = SimpleNamespace(
        server=SimpleNamespace(upstream="https://example.invalid"),
        remote=lambda p: ("mapped", *p.split("/")[2:]),
        _roots=lambda: {("private",): ("mapped",)},
    )
    svc.lib.rt = SimpleNamespace(cfg=cfg)
    monkeypatch.setattr(td.fingerprint, "account", lambda *_: {})
    return svc, song


def test_directory_capture(app, monkeypatch):
    svc, song = app
    calls = []

    async def request(client, auth, route, **kw):
        calls.append((route, kw))
        return {"song": song}

    monkeypatch.setattr(td, "_request", request)
    before = svc.lib.catalog.run(history)
    with pytest.raises(Failure):
        asyncio.run(svc.execute(cmd("directories", lookup=True)))
    asyncio.run(svc.execute(cmd("directories", consent=True)))
    assert not calls
    request_cmd = cmd("directories", consent=True, lookup=True)
    view = asyncio.run(svc.execute(request_cmd))
    assert view["report"]["stats"]["directoryCount"] == 1
    assert asyncio.run(svc.execute(request_cmd)) == view
    assert calls == [("getSong", {"id": "0"})]
    bundle = asyncio.run(svc.execute(cmd("package", consent=True)))
    assert "/private" not in json.dumps(bundle)
    assert v.replay(**bundle)["report"] == view["report"]
    assert svc.lib.catalog.run(history) == before


@pytest.mark.parametrize("mismatch", [True, False])
def test_directory_failure(app, monkeypatch, mismatch):
    svc, song = app

    async def request(*args, **kw):
        if mismatch:
            return {"song": dict(song, size=1)}
        raise TimeoutError()

    monkeypatch.setattr(td, "_request", request)
    view = asyncio.run(svc.execute(cmd("directories", consent=True, lookup=True)))
    assert not view["report"]["stats"].get("directoryCount")
    assert view["report"]["directoryReasons"] == {
        ("文件身份变化" if mismatch else "详情查询失败"): 1
    }


@pytest.mark.parametrize("issue", ["missing", "duplicate", "protected"])
def test_partial_snapshot_keeps_valid_members(tmp_path, issue):
    svc = service(tmp_path)

    def run(db):
        _legacy(db, 4)
        db.execute("DELETE FROM batch_items WHERE track!=1")
        for i in range(4):
            song = dict(
                title=f"曲目{i}",
                album="首张",
                artist="甲",
                albumId="aa",
                duration="220",
            )
            for src in ("原曲", "getSong"):
                catalog._put(db, "a", str(i), src, song, identity=f"file{i}")
            db.execute(
                "UPDATE tracks SET summary=? WHERE id=?",
                (json.dumps(dict(song, track=str(90 + i))), i + 1),
            )
        v.freeze(db, cmd("create"))
        db.execute("UPDATE trials SET state='完成'")
        db.execute("UPDATE trial_items SET result='{}'")
        rows = [dict(source="qq", id="a", title="首张", year="2008")] + [
            dict(
                song,
                title=f"曲目{i}",
                track=str(i + 1),
                discNumber="1",
                id=str(i),
                source="qq",
            )
            for i in range(4)
        ]
        db.execute(
            "UPDATE trial_albums SET result=?", (json.dumps(dict(items=[rows])),)
        )
        if issue == "missing":
            db.execute("UPDATE tracks SET review=1 WHERE id=4")
        elif issue == "duplicate":
            db.execute("UPDATE tracks SET identity='file2' WHERE id=4")
        else:
            db.execute(
                "INSERT INTO field_locks(track,field,value) VALUES(4,'track','6')"
            )
        before = history(db)
        view = v.command(db, cmd("peers", consent=True))
        assert view["report"]["stats"]["peerStored"] >= 1
        assert not view["report"]["stats"].get("peerAdded")
        assert view["report"]["peerSummary"]["groups"] == {"部分证据待核对": 1}
        assert before == history(db)
        bundle = v.command(db, cmd("package", consent=True))
        assert v.replay(**bundle)["report"] == view["report"]

    svc.lib.catalog.run(run)


def test_directory_race(app, monkeypatch):
    svc, song = app

    async def request(*args, **kw):
        svc.lib.catalog.run(lambda db: db.execute("UPDATE tracks SET review=1"))
        return {"song": song}

    monkeypatch.setattr(td, "_request", request)
    with pytest.raises(Failure):
        asyncio.run(svc.execute(cmd("directories", consent=True, lookup=True)))
