"""v0.3.5 标签样本、读取边界、任务快照及批量复核。"""

import io
import sqlite3
import time

import pytest

from zmusic import audit, catalog, investigation, quality, review, rules, tags
from zmusic.library import Command
from zmusic.settings import Failure


@pytest.mark.parametrize(
    "raw,want",
    [("ÿᇾ葢⩶敧൧⽎Ꙧh", "我的未来不是梦"), ("ÿ쿾厂｢~", "苏打绿"), ("ÿヾ㈀", "02")],
)
def test_shift(raw, want):
    result = rules.inspect_field("track" if want == "02" else "title", raw, want)
    assert result[:2] == (want, "待核实")


@pytest.mark.parametrize(
    "raw,expected,fmt",
    [
        ("ÖÜ½ÜÂ×", "周杰伦", "优先 ID3v1 · 6/30 字节"),
        ("ÆßÀïÏã", "七里香", "优先 ID3v1 · 6/30 字节"),
        ("ÍõÈôÁÕ", "王若琳", "优先 ID3v2 TPE2 · Encoding.LATIN1"),
    ],
)
def test_encoding(raw, expected, fmt):
    value, level, _ = rules.inspect_field("artist", raw, "")
    assert value == expected and level == "待核实"
    assert "GBK" in rules.diagnosis("artist", raw, "", fmt, value)


def test_prefix():
    left = "You Spin Me Round (Like A Reco"
    full = left + "rd)"
    assert "截断" in rules.diagnosis("title", left, full, "优先 ID3v1 · 30/30 字节", "")
    assert not rules.diagnosis("title", left, full, "未知", "")
    assert not rules.diagnosis("title", left, "其他", "优先 ID3v1 · 30/30 字节", "")
    assert "附加说明" in rules.diagnosis(
        "album", "Disc 1 English", "Disc 1 English 英文盘", "", ""
    )
    assert "冲突" in rules.diagnosis("album", "Disc 1", "Disc 2", "", "")


def test_probe():
    audio = bytes(71000) + (bytes.fromhex("fffb9000") + bytes(413)) * 600
    meter = tags.Meter(lambda: False)
    stream = tags.Ranges(
        None, io.BytesIO(audio), len(audio), meter, time.monotonic() + 5
    )
    result = tags.parse(stream, "mp3")
    assert (
        result["duration"] == "16"
        and meter[0] <= 3 * tags.BLOCK
        and set(stream.blocks)
        == {0, tags.BLOCK, (len(audio) - 1) // tags.BLOCK * tags.BLOCK}
    )
    assert "二次偏移" in result["_evidence"]["探测"]


@pytest.mark.parametrize(
    "audio,reason",
    [
        (b"fLaC" + bytes(200000), "invalid_audio_format_mismatch"),
        (bytes(200000), "invalid_audio_no_frame"),
        (bytes(50000), "range_limit"),
        (bytes(200000), "cancelled"),
    ],
)
def test_bad_audio(audio, reason):
    meter = tags.Meter(lambda: reason == "cancelled")
    reader = tags.Ranges(
        None, io.BytesIO(audio), len(audio), meter, time.monotonic() + 5
    )
    with pytest.raises(Failure, match=reason):
        tags.parse(reader, "mp3")
    assert meter[0] < len(audio)
    assert meter.probe["停止"] == reason


def test_large_tag_and_deadline():
    with pytest.raises(Failure, match="range_limit"):
        tags.parse(io.BytesIO(b"ID3\x04\x00\x00\x7f\x7f\x7f\x7f" + bytes(90000)), "mp3")
    meter = tags.Meter(lambda: False)
    with pytest.raises(TimeoutError):
        tags.parse(
            tags.Ranges(None, io.BytesIO(bytes(200000)), 200000, meter, 0), "mp3"
        )
    assert meter[0] == 0 and meter.probe["停止"] == "读取超时"


def test_same_source_new_evidence(tmp_path):
    c = catalog.Catalog(tmp_path)
    for src, data in [("原曲", {"artist": "A"}), ("getSong", {})]:
        c.run(catalog._put, "a", "one", src, data)

    def call(action="corrections", **kw):
        return c.run(review.overview, Command(action=action, scope="a", **kw))

    call("reparse", token=call()["token"])
    current = call()
    call(
        "review_decision",
        token=current["token"],
        name=current["rows"][0]["key"],
        reason="拒绝",
    )
    rejected = call()
    c.run(catalog._put, "a", "one", "标签证据", {"artist": "优先 ID3v1 · 1/30 字节"})
    assert call()["changes"] == {"证据变化": 1}
    with pytest.raises(Failure):
        call("reparse", token=rejected["token"])
    call("reparse", token=call()["token"])
    assert call()["rows"][0]["decision"] == "拒绝"
    assert "可批量确认" not in call()["categories"]


def test_task_snapshot(tmp_path):
    c = catalog.Catalog(tmp_path)
    task = c.run(investigation.prepare, "a", "probe", ["one", "two", "three"], {})
    values = {
        "原曲": {"title": "=CMD()", "artist": "C:\\secret\\name"},
        "标签证据": {"title": "优先 ID3v1 · 30/30 字节"},
        "搜索证据": {"直连": "关键词 private · 偏移 100 · 2 条 · 同名异曲"},
        "资源": {"直连 search3": "未命中 ID"},
    }
    c.run(
        investigation.finish,
        task,
        "one",
        {
            "values": values,
            "errors": {},
            "meter": [7, 0],
            "state": "成功",
            "fmt": "mp3",
        },
        "",
    )
    c.run(
        investigation.finish,
        task,
        "two",
        {
            "values": {},
            "errors": {"原曲": "invalid_audio_no_frame"},
            "meter": [2, 0],
            "state": "失败",
            "fmt": "mp3",
        },
        "invalid_audio_no_frame",
    )
    c.run(catalog._put, "a", "one", "原曲", {"title": "new title"})
    cmd = Command(action="export", name="task", tid=task, scope="a")
    rows = c.run(audit.export, cmd)
    assert [r["state"] for r in rows] == ["成功", "失败", "待处理"]
    assert rows[0]["原曲_title"] == "'=CMD()" and "30/30" in rows[0]["证据_title"]
    assert "同名异曲" in rows[0]["直连"] and not any(
        s in str(rows) for s in ("secret", "private", "new title")
    )
    cmd.scope = "b"
    with pytest.raises(Failure):
        c.run(audit.export, cmd)


def test_bulk_and_history(tmp_path):
    c = catalog.Catalog(tmp_path)

    def call(action="corrections", **kw):
        return c.run(
            review.overview, Command(action=action, scope="a", stage="可批量确认", **kw)
        )

    c.run(
        catalog._put,
        "a",
        "one",
        "原曲",
        {"artist": "ÖÜ½ÜÂ×", "title": "歌曲", "year": "2010"},
    )
    c.run(catalog._put, "a", "one", "getSong", {})
    call("reparse", token=call()["token"])
    preview = call()
    keys = [r["key"] for r in preview["rows"]]
    assert len(keys) == 2
    with pytest.raises(Failure):
        call("review_batch", keys=keys + ["no"], reason="确认", token=preview["token"])
    assert call()["totals"]["已确认补全"] == 0
    call("review_batch", keys=keys, reason="确认", token=preview["token"])
    assert call()["totals"]["已确认补全"] == 2
    with pytest.raises(Failure):
        call("review_batch", keys=keys, reason="撤销", token=preview["token"])
    call("review_batch", keys=keys, reason="撤销", token=call()["token"])
    assert call()["totals"]["已确认补全"] == 0
    c.run(catalog._put, "a", "one", "getSong", {"title": "歌曲"})
    assert call()["changed"]
    call("reparse", token=call()["token"])
    assert call()["changes"]["撤销"] == 1
    call("undo_corrections", token=call()["token"])
    assert call()["run"] == preview["run"]


def test_migration(tmp_path):
    c = catalog.Catalog(tmp_path)
    c.run(catalog._put, "a", "one", "原曲", {"artist": "A"})
    with sqlite3.connect(c.path) as db:
        db.executescript(
            "DROP TABLE correction_history; ALTER TABLE corrections DROP COLUMN evidence_hash; PRAGMA user_version=5;"
        )
    view = c.run(c.overview, "a", "", "", False, 0)
    assert view["version"] == 14 and view["total"] == 1 and view["backups"]


def test_duration_selection_shows_song_and_preserves_source(tmp_path):
    c = catalog.Catalog(tmp_path)
    for i in range(41):
        c.run(
            catalog._put, "a", str(i), "原曲", {"title": "原曲名", "artist": "原歌手"}
        )
        c.run(
            catalog._put,
            "a",
            str(i),
            "getSong",
            {"title": "同名", "album": str(i), "duration": 243},
        )
    c.run(catalog._put, "b", "40", "getSong", {"title": "另一分区"})
    cmd = Command(action="corrections", scope="a", stage="时长未验证", page=1)
    preview = c.run(review.overview, cmd)
    cmd.missing = next(iter(preview["durations"]))
    result = c.run(review.overview, cmd)
    assert result["total"] == 41 and len(result["rows"]) == 1
    row = result["rows"][0]
    assert (row["sid"], row["title"], row["artist"], row["album"]) == (
        "40",
        "同名",
        "原歌手",
        "40",
    )
    assert row["field"] == "duration" and row["left"] is None and row["right"] == "243"
    assert row["label"] == "待取样" and result["token"] == preview["token"]
    exported = c.run(audit.export, Command(action="export", scope="a", name="quality"))
    assert all("title" not in r for r in exported if r["section"] == "时长未验证")


def test_quality_export(tmp_path):
    c = catalog.Catalog(tmp_path)
    for source, v in [
        ("标签证据", {"title": "优先 ID3v1 · 30/30 字节", "格式": "ID3v1"}),
        ("原曲", {"title": "You Spin Me Round (Like A Reco", "track": "?????"}),
        ("getSong", {"title": "You Spin Me Round (Like A Record)"}),
        ("search3", {"track": "1"}),
    ]:
        c.run(catalog._put, "a", "one", source, v)
    rows = c.run(audit.export, Command(action="export", scope="a", name="quality"))
    title = next(
        x for x in rows if x["section"] == "全部字段" and x["field"] == "title"
    )
    assert title["protected"] and "30/30" in title["evidence"]
    assert (
        "原曲无效"
        in next(x for x in rows if x["section"] == "搜索轨号待核实")["reason"]
    )
    report = c.run(
        quality.differences,
        Command(action="differences", scope="a", source="search3", missing="track"),
    )
    assert report["rows"][0]["label"] == "待核实候选"


@pytest.mark.parametrize(
    "legacy,frames", [(True, True), (True, False), (False, True), (False, False)]
)
def test_bad_id3_independent_results(legacy, frames):
    data = b"ID3\x03\x00\x00\x80\x00\x00\x00" + bytes(200)
    data += (bytes.fromhex("fffb9000") + bytes(413)) * 600 if frames else bytes(250000)
    if legacy:
        data += b"TAGRecovered" + bytes(116)
    meter = tags.Meter(lambda: False)
    stream = tags.Ranges(None, io.BytesIO(data), len(data), meter, time.monotonic() + 5)
    if not legacy and not frames:
        with pytest.raises(Failure, match="invalid_audio_tags"):
            tags.parse(stream, "mp3", True)
    else:
        item = tags.parse(stream, "mp3", True)
        assert (item.get("title") == "Recovered") == legacy
        assert bool(item.get("duration")) == frames
    assert meter.probe["标签异常"] == "长度编码异常"
    assert "MPEG 追加读取" in meter.probe["探测"]
    assert meter[0] < len(data)


def test_search_uses_existing_verified_detail(tmp_path, monkeypatch):
    import asyncio

    from zmusic import library

    c = catalog.Catalog(tmp_path)
    c.run(catalog._put, "a", "one", "getSong", {"title": "Song", "track": "3"})
    obj = object.__new__(library.Library)
    obj.record = {"values": {}, "errors": {}, "stages": {}}

    async def db(fn, *args):
        return c.run(fn, *args)

    obj.db = db
    monkeypatch.setattr(library, "create_app", lambda cfg: None)
    calls = []

    async def request(client, auth, route, **kwargs):
        calls.append(route)
        return {"searchResult3": {"song": [{"id": "one", "title": "Song"}]}}

    monkeypatch.setattr(library, "_request", request)
    asyncio.run(obj._item(None, "a", "search", None, {}, "one", None, [0, 0]))
    assert calls == ["search3", "search3"]
    result = c.run(
        review.overview, Command(action="corrections", stage="搜索回查结果", scope="a")
    )
    assert result["total"] == 1 and result["rows"][0]["直连"].startswith("恢复命中")
    assert result["rows"][0]["detail"] == "详情已验证"
