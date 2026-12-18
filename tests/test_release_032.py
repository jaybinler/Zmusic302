"""v0.3.2 使用隔离资料库与模拟上游。"""

import asyncio
import io
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from PIL import Image

from zmusic import audit, catalog, cloud, library, quality, storage
from zmusic import investigation as inv
from zmusic.library import Command
from zmusic.settings import Failure, load


def test_duplicates(tmp_path):
    cat = catalog.Catalog(tmp_path)

    def seed(db):
        for title in ("one", "one", "two"):
            tid = inv.prepare(db, "a", "probe", ["1"], {})
            inv.finish(
                db,
                tid,
                "1",
                {
                    "errors": {},
                    "values": {"原曲": {"title": title}},
                    "fmt": "mp3",
                    "meter": [1, 0],
                    "state": "成功",
                },
                "",
            )
        db.execute("UPDATE tasks SET status='完成'")

    cat.run(seed)
    cmd = Command(action="estimate", scope="a", duplicates_only=True, before=9999999999)
    info = cat.run(audit.cleanup, cmd, cat)
    assert info["ids"] == [1] and info["duplicates"] == 1
    cmd.action = "cleanup"
    cmd.token = info["token"]
    cat.run(audit.cleanup, cmd, cat)
    assert cat.run(
        lambda db: [r[0] for r in db.execute("SELECT id FROM tasks ORDER BY id")]
    ) == [2, 3]


def test_migration(tmp_path):
    cat = catalog.Catalog(tmp_path)
    with closing(sqlite3.connect(cat.path)) as db, db:
        db.executescript(catalog.SCHEMA + catalog.MIGRATE_2 + catalog.MIGRATE_3)
        db.execute("INSERT INTO tasks(scope,kind) VALUES('a','probe')")
        db.execute("INSERT INTO failures VALUES(1,'1','read_failed')")
    cmd = Command(action="issues", scope="a", tid=1)
    data = cat.run(audit.issues, cmd)
    assert data["rows"][0]["stage"] == "未知" and data["options"] == {}
    assert len(list(tmp_path.glob("*.bak"))) == 1


def test_domain_sources(tmp_path):
    cfg = load("config.example.yaml")
    store = storage.Store(tmp_path)
    url = "https://cdn.example.org/data?token=secret"
    with closing(store.db):
        for src in ("播放", "诊断", "原曲", "伴随", "原曲"):
            cloud.discover(url, cfg, store, src)
            with pytest.raises(Failure):
                asyncio.run(cloud.validate(url, cfg.playback.cdn_hosts))
        assert store.db.execute("SELECT count(*) FROM hosts").fetchone()[0] == 1
        assert store.db.execute("SELECT count(*) FROM host_sources").fetchone()[0] == 4
        assert "secret" not in "".join(store.db.iterdump())


def test_paging_retry_and_cleanup(tmp_path):
    cat = catalog.Catalog(tmp_path)

    def seed(db):
        ids = list(map(str, range(121)))
        task = inv.prepare(db, "a", "probe", ids, {"local": False})
        for sid in ids:
            errors = {"直连 search3": "未命中 ID"}
            if sid == "0":
                errors["原曲"] = "unapproved_host"
            inv.finish(
                db,
                task,
                sid,
                {
                    "errors": errors,
                    "hosts": {"原曲": "cdn.example.org"},
                    "values": {} if sid == "0" else {"原曲": {"title": "x"}},
                    "fmt": "mp3",
                    "meter": [3, 0],
                    "state": "成功",
                },
                "未命中 ID",
            )
        db.execute("UPDATE tasks SET status='部分失败'")
        inv.prepare(db, "a", "probe", ["pending"], {})
        catalog._put(db, "a", "1", "getSong", {"album": "a", "albumId": "one"})
        return task

    tid = cat.run(seed)
    cmd = Command(action="issues", scope="a", tid=tid, page=3)
    page = cat.run(audit.issues, cmd)
    assert (page["total"], page["count"], len(page["rows"])) == (122, 121, 2)
    assert page["hosts"][0]["tracks"] == 1
    assert (
        len(
            cat.run(
                audit.export,
                Command(action="export", scope="a", tid=tid, name="issues"),
            )
        )
        == 122
    )
    with pytest.raises(Failure):
        cat.run(audit.issues, Command(action="issues", scope="b", tid=tid))
    cmd.host = "cdn.example.org"
    cmd.token = cat.run(audit.issues, cmd)["token"]
    with pytest.raises(Failure):
        cat.run(audit.retry, cmd, "a", [])
    assert cat.run(audit.retry, cmd, "a", [cmd.host])[:2] == ("tags", ["0"])
    assert cat.run(audit.retry, cmd, "a", ["*.example.org"])[:2] == ("tags", ["0"])
    cmd.host = ""
    cmd.fmt = "mp3"
    cmd.stage = "直连 search3"
    with pytest.raises(Failure):
        cat.run(audit.retry, cmd, "a", [])
    cmd.token = cat.run(audit.issues, cmd)["token"]
    kind, ids, _ = cat.run(audit.retry, cmd, "a", [])
    assert kind == "search" and len(ids) == 121
    check = Command(action="estimate", scope="a", before=9999999999)
    preview = cat.run(audit.cleanup, check, cat)
    assert preview["ids"] == [tid]
    check.action = "cleanup"
    with pytest.raises(Failure):
        cat.run(audit.cleanup, check, cat)
    check.token = preview["token"]
    backup = cat.run(audit.cleanup, check, cat)["backup"]
    assert (
        cat.run(lambda db: db.execute("SELECT sid FROM work").fetchone()[0])
        == "pending"
    )
    assert (
        cat.run(lambda db: db.execute("SELECT count(*) FROM credits").fetchone()[0])
        == 1
    )
    cat.run(cat.maintain, "restore", backup)
    assert cat.run(audit.issues, cmd)["total"] == 121


@pytest.mark.parametrize(
    "field,left,right,label",
    [
        ("artist", "陳奕迅、王菲", "王菲 / 陈奕迅", "标准化后一致"),
        ("title", "01. ＡＢＣ", "abc", "标准化后一致"),
        ("title", "歌（Live）", "歌", "版本冲突"),
        ("year", "2024-02-29", "2024", "标准化后一致"),
        ("year", "2023-02-29", "2023", "疑似错误"),
        ("track", "03/12", "3", "标准化后一致"),
        ("track", "3/12", "3/11", "需要人工复核"),
        ("duration", "3:00.2", "181", "可接受差异"),
        ("duration", None, "", "未验证"),
    ],
)
def test_classify(field, left, right, label):
    assert quality.classify(field, left, right)[0] == label


def test_report_export(tmp_path):
    cat = catalog.Catalog(tmp_path)
    cat.run(catalog._put, "a", "1", "getSong", {"title": "标题", "artist": "艺术家"})
    cmd = Command(action="export", name="report", scope="a", sources=["getSong"])
    rows = cat.run(audit.export, cmd)
    assert rows[-1]["total"] == 1 and rows[-1]["common"] == "getSong"
    assert all(row["partition"] == "a" for row in rows)


def test_lookup(monkeypatch):
    offsets = []

    async def request(*args, **kwargs):
        offsets.append(kwargs["songOffset"])
        return {"searchResult3": {"song": [{"id": str(len(offsets)), "title": "同名"}]}}

    monkeypatch.setattr(library, "_request", request)
    hit, status = asyncio.run(library._search(None, None, {"id": "2", "title": "同名"}))
    assert offsets == [0, 1] and hit["id"] == "2" and status == "回查命中"


def test_candidates_and_export(tmp_path):
    cat = catalog.Catalog(tmp_path)
    cmd = Command(action="insights", scope="a", source="原曲", name="differences")
    for sid in ("1", "2", "3"):
        cat.run(
            catalog._put,
            "a",
            sid,
            "getSong",
            {
                "title": "x",
                "album": "合辑",
                "albumId": "one",
                "discNumber": "2" if sid == "3" else "1",
                "coverArt": "id" if sid == "1" else "",
            },
        )
        cat.run(catalog._put, "a", sid, "search3", {"track": "1"})
    cat.run(
        catalog._put,
        "a",
        "1",
        "资源",
        {
            "直连 getCoverArt": "可用",
            "直连 getLyrics": "无资源",
            "直连 getLyricsBySongId": "同步歌词",
            "内嵌歌词": "纯文本",
        },
    )
    cat.run(
        catalog._put,
        "a",
        "1",
        "歌词指纹",
        {"getLyricsBySongId": quality.lyric_signature("[00:03.1]abc")},
    )
    cat.run(
        catalog._put,
        "a",
        "1",
        "原曲",
        {"title": "=SUM(A1)", "artist": "https://url?token=secret", "lyrics": "def"},
    )
    im = io.BytesIO()
    Image.new("RGB", (8, 8)).save(im, "PNG")
    cat.run(audit.cache_cover, "a", "1", im.getvalue())
    assert cat.run(quality.covers, cmd)["total"] == 2
    assert [
        ("重复" in r["flags"]) for r in cat.run(quality.sequences, cmd)["rows"]
    ] == [True, True, False]
    assert set(cat.run(quality.insights, cmd)["lyrics"][0]["flags"]) == {
        "正文不同",
        "可升级同步",
        "仅 ID 接口命中",
    }
    assert quality.lyric_signature("[00:03.1]abc") == quality.lyric_signature(
        "[00:03.100]abc"
    )
    rows = cat.run(audit.export, cmd)
    assert rows[0]["left"].startswith("'=") and "secret" not in str(rows)


def test_sidecars_without_audio(tmp_path, monkeypatch):
    monkeypatch.setenv("ZMUSIC_READONLY_ROOT", str(tmp_path))
    (tmp_path / "sample.lrc").write_text("[00:01]文字", encoding="utf8")
    Image.new("RGB", (8, 8)).save(tmp_path / "cover.png")
    lib = library.Library(
        SimpleNamespace(store=SimpleNamespace(path=tmp_path / "store"))
    )
    cat = lib.catalog
    cat.run(
        catalog._put,
        "a",
        "1",
        "资源",
        {"直连 getCoverArt": "缺少引用", "直连 getLyricsBySongId": "无资源"},
    )
    for part, stage in (("cover", "新增覆盖封面"), ("lrc", "新增覆盖歌词")):
        meter = [0, 0]
        lib.options = {"part": part, "local": True}
        lib.record = {"values": {}, "stages": {}, "errors": {}}
        asyncio.run(lib._companions(None, "a", "1", ("sample.mp3",), meter))
        assert meter[0] == 0 and meter[1] > 0
        assert lib.record["stages"] == {stage: "成功"}
    cmd = Command(action="insights", scope="a")
    assert cat.run(quality.insights, cmd)["totals"]["有歌词"] == 1
    assert not cat.run(audit.without_resource, "a", ["1"], "both")
