"""v0.3.4 使用隔离资料库、合成标签和模拟搜索页面。"""

import asyncio
import io
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest
from mutagen.id3 import ID3, TIT2

from zmusic import audit, catalog, library, quality, review, rules, tags
from zmusic import investigation as inv
from zmusic.library import Command
from zmusic.settings import Failure


@pytest.mark.parametrize("codec", ["gbk", "utf-16"])
def test_reversible(codec):
    broken = "周杰伦".encode(codec).decode("latin1")
    assert quality.classify("artist", broken, "周杰伦")[0] == "编码还原一致"
    assert quality.classify("artist", broken, "")[0] == "待核实候选"
    assert not rules.safe_candidate("artist", broken, "")
    assert quality.classify("artist", broken, "另一人")[0] == "需要人工复核"


@pytest.mark.parametrize(
    "text", ["Beyoncé", "François", "Hélène", "中文 & Beyoncé", "João", "日本語"]
)
def test_foreign(text):
    assert not rules.decoding(text)[0]
    assert quality.classify("title", text, text)[0] == "完全一致"


@pytest.mark.parametrize(
    "field,left,right,expected",
    [
        ("track", "?????", "", "疑似错误"),
        ("track", "ÿヾ㈀", "2", "疑似错误"),
        ("track", "07/012", "7/12", "标准化后一致"),
        ("discNumber", "2/3", "2/4", "需要人工复核"),
        ("discNumber", "3/2", "3", "疑似错误"),
        ("year", "2023-02-29", "2023", "疑似错误"),
        ("year", "2024年2月29日", "2024", "标准化后一致"),
        ("duration", "201", "200", "可接受差异"),
        ("duration", "199", "200", "可接受差异"),
        ("duration", "198.999", "200", "需要人工复核"),
        ("duration", "200.0", "200", "标准化后一致"),
        ("artist", "", "", "双方缺失"),
        ("title", "歌", "歌（现场版）", "版本冲突"),
    ],
)
def test_field_rules(field, left, right, expected):
    assert quality.classify(field, left, right)[0] == expected


def test_traditional_low_bytes_require_evidence():
    assert quality.classify("title", "·N", "種")[0] == "编码还原一致"
    assert rules.decoding("·N")[0] == ""
    assert (
        quality.classify("title", "淚妝".encode("gbk").decode("latin1"), "淚妝")[0]
        == "编码还原一致"
    )


def test_sources():
    buf = io.BytesIO()
    tag = ID3()
    tag.add(TIT2(encoding=3, text=["新标题"]))
    tag.save(buf)
    buf.seek(0, 2)
    buf.write(bytes(200000) + b"TAG" + b"A" * 30 + bytes(95))
    buf.seek(0)
    sample = tags.parse(buf, "mp3", True)
    assert sample["title"] == "新标题"
    info = sample["_evidence"]["title"]
    assert "ID3v2" in info and "ID3v1" in info and "30/30" in info


def test_migration(tmp_path):
    cat = catalog.Catalog(tmp_path)
    with closing(sqlite3.connect(cat.path)) as db, db:
        db.executescript(
            catalog.SCHEMA + catalog.MIGRATE_2 + catalog.MIGRATE_3 + audit.MIGRATION
        )
        db.execute("INSERT INTO tracks(scope,sid,summary) VALUES('a','old','{}')")
    result = cat.run(cat.overview, "a", "", "", False, 0)
    assert result["version"] == 12 and result["total"] == 1
    with closing(sqlite3.connect(next(tmp_path.glob("*.bak")))) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 4
    cat.run(cat.maintain, "restore", result["backups"][0])
    assert cat.run(cat.overview, "a", "", "", False, 0)["total"] == 1


@pytest.fixture
def cat(tmp_path):
    c = catalog.Catalog(tmp_path)
    for scope in ("a", "b"):
        c.run(
            catalog._put,
            scope,
            "1",
            "原曲",
            {
                "title": "ÎÒºÜÃ¦",
                "artist": "ÖÜ½ÜÂ×",
                "duration": 202,
                "year": "2006-12-15",
                "track": "07",
            },
        )
        c.run(
            catalog._put,
            scope,
            "1",
            "getSong",
            {"title": "我很忙", "duration": 201, "year": 2006, "track": 7},
        )
    return c


def test_offline(cat, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("offline operation attempted I/O")

    for fn in (
        library.cloud.resolve,
        library._request,
        library.companions.local_tags,
        tags.extract,
    ):
        monkeypatch.setattr(fn.__module__ + "." + fn.__name__, forbidden)
    lib = library.Library(SimpleNamespace(store=SimpleNamespace(path=cat.path)))

    def call(action="corrections", scope="a", **kwargs):
        return asyncio.run(lib.execute(Command(action=action, scope=scope, **kwargs)))

    preview = call()
    assert preview["totals"]["原始冲突"] == 3
    assert preview["totals"]["双方有效"] == 4
    assert not preview["totals"].get("有效一致")
    assert preview["categories"]["待核实"]["fields"] == 1
    call("reparse", token=preview["token"])
    saved = call()
    assert saved["active"] and not call(scope="b")["active"]
    assert saved["totals"]["生效派生值"] == 3
    call("reparse", token=saved["token"])
    row = next(r for r in saved["rows"] if r["field"] == "artist")
    assert "effective" not in row
    call("review_decision", token=saved["token"], name=row["key"], reason="确认")
    confirmed = call()
    assert confirmed["totals"]["已确认补全"] == 1
    call("undo_corrections", token=confirmed["token"])
    undone = call()
    assert not undone["active"] and not undone["totals"]["生效派生值"]
    call("reparse", token=undone["token"])
    assert call()["totals"]["已确认补全"] == 1
    assert (
        cat.run(lambda db: db.execute("SELECT count(*) FROM corrections").fetchone()[0])
        == 4
    )
    assert (
        cat.run(lambda db: db.execute("SELECT count(*) FROM tasks").fetchone()[0]) == 0
    )
    assert (
        cat.run(
            lambda db: json.loads(
                db.execute(
                    "SELECT value FROM observations WHERE source='原曲'"
                ).fetchone()[0]
            )
        )["title"]
        == "ÎÒºÜÃ¦"
    )
    stale = call()["token"]
    cat.run(catalog._put, "a", "1", "原曲", {"title": "另一首"})
    with pytest.raises(Failure, match="selection_changed"):
        call("reparse", token=stale)


def test_review_export(cat):
    cat.run(
        catalog._put,
        "a",
        "2",
        "原曲",
        {"title": "=1+1", "artist": "C:\\music\\secret.mp3"},
    )
    cat.run(catalog._put, "a", "2", "getSong", {"title": "歌曲"})
    cat.run(
        catalog._put,
        "a",
        "2",
        "资源",
        {
            "直连 search3": "未命中 ID",
            "网关 search3": "未命中 ID",
            "直连 getLyricsBySongId": "无资源",
        },
    )
    cat.run(catalog._put, "a", "2", "search3", {"track": 2})
    cmd = Command(action="corrections", scope="a")
    data = cat.run(review.overview, cmd)
    assert data["categories"]["搜索未命中"]["tracks"] == 1
    assert data["categories"]["时长未验证"]["tracks"] == 1
    assert data["categories"]["搜索轨号待核实"]["tracks"] == 1
    report = cat.run(inv.analyze, cmd)
    assert report["stats"]["year"]["原曲"]["有效"] == 1
    assert report["layers"]["时长容差"] == 1
    assert report["pairs"]["lyrics"]["不适用"] == 2
    rows = cat.run(audit.export, Command(action="export", scope="a", name="quality"))
    assert "secret" not in str(rows)
    assert any(r.get("left") == "'=1+1" for r in rows)
    assert sum(r["section"] == "全部字段" for r in rows) == 16


def test_search_trace(monkeypatch):
    async def request(*args, **kwargs):
        return {"searchResult3": {"song": [{"id": "other", "title": "同名"}]}}

    monkeypatch.setattr(library, "_request", request)
    trace = []
    with pytest.raises(Failure, match="未命中 ID"):
        asyncio.run(library._search(None, None, {"id": "1", "title": "同名"}, trace))
    assert len(trace) == 2 and "同名异曲" in trace[0] and "重复页" in trace[1]
