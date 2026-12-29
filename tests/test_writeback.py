"""D07 使用临时资料库和合成静音，绝不依赖现场曲库。"""

import asyncio
import base64
import io
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mutagen import id3
from mutagen.mp4 import MP4FreeForm
from PIL import Image

from zmusic import (
    batch_store,
    catalog,
    copy_tags,
    enrichment,
    metadata_overlay,
    source_match,
    write_plan,
    writeback,
)
from zmusic.online import Request as Edit
from zmusic.settings import Failure, Mapping
from zmusic.storage import digest

SCOPE = "a" * 64


def make_service(db):
    mapping = Mapping(
        name="主音乐库",
        local_enabled=True,
        nas_local_dir="/Music",
        mount_115_dir="/mount/音乐",
        remote_115_dir="/音乐",
    )
    rt = SimpleNamespace(cfg=SimpleNamespace(mappings=[mapping]))
    return writeback.Service(SimpleNamespace(catalog=db, restoring=False, rt=rt))


def silence(path):
    ffmpeg = shutil.which("ffmpeg") or next(
        Path(".tools/ffmpeg").rglob("ffmpeg*.exe"), None
    )
    if not ffmpeg:
        pytest.skip("需要 ffmpeg 生成静音")
    subprocess.run(
        [
            str(ffmpeg),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-t",
            "0.3",
            str(path),
        ],
        check=True,
    )
    return str(ffmpeg)


def decoded_audio(executable, path):
    return subprocess.check_output(
        [
            executable,
            "-v",
            "error",
            "-xerror",
            "-i",
            str(path),
            "-map",
            "0:a:0",
            "-f",
            "s16le",
            "pipe:1",
        ],
        timeout=10,
    )


def custom_tag(path, create=False):
    song = copy_tags.FORMATS[path.suffix](path)
    if song.tags is None:
        song.add_tags()
    if path.suffix == ".mp3":
        if create:
            song.tags.add(id3.TXXX(encoding=3, desc="EXTRA", text=["custom"]))
            song.save()
        return str(song.tags["TXXX:EXTRA"])
    key = "extra" if path.suffix == ".flac" else "----:com.apple.iTunes:EXTRA"
    if create:
        song.tags[key] = [
            "custom" if path.suffix == ".flac" else MP4FreeForm(b"custom")
        ]
        song.save()
    return song.tags[key][0]


def cover():
    buf = io.BytesIO()
    Image.new("RGB", (120, 120), "blue").save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


@pytest.mark.parametrize("ext", [".flac", ".mp3", ".m4a"])
def test_copy_formats(tmp_path, ext):
    path = tmp_path / ("静音" + ext)
    executable = silence(path)
    extra = custom_tag(path, True)
    samples = decoded_audio(executable, path)
    audio = copy_tags.audio_hash(path)
    fields = {
        "title": "测试",
        "artist": "歌手",
        "album": "专辑",
        "albumArtist": "多人",
        "composer": "甲",
        "lyricist": "乙",
        "genre": "流行",
        "track": "2/9",
        "discNumber": "1/2",
        "year": "2024",
        "lyrics": "[00:00.00]歌词",
        "coverArt": cover(),
    }
    copy_tags.write_copy(path, fields)
    copy_tags.write_copy(path, {"title": "更新"})
    after, conflicts = copy_tags.read(path)
    assert after["title"] == "更新" and not conflicts
    assert after["lyrics"] == fields["lyrics"] and after["composer"] == "甲"
    assert copy_tags.audio_hash(path) == audio
    assert samples and decoded_audio(executable, path) == samples
    assert custom_tag(path) == extra


def test_decisions():
    garbled = "你好".encode("gbk").decode("latin1")
    old = {"title": garbled, "artist": "Beyoncé", "track": "1/9", "album": "聽見愛"}
    rows, values = write_plan.plan(old, set(), {"track": "2"}, [], {"title": "你好"})
    assert values == {"title": "你好", "track": "2/9", "album": "听见爱"}
    assert len(rows) == 3
    for text in (garbled, "坏�", "東京", "???"):
        rows, values = write_plan.plan(
            {"title": text}, set(), {"artist": "改名"}, [], {}
        )
        assert not values and any(r["review"] for r in rows)
    assert write_plan.plan({"title": "愛してる"}, set(), {}, [], {}) == ([], {})
    assert not write_plan.plan({}, set(), {"album": "聽見愛"}, ["album"], {})[1]
    assert not write_plan.plan({}, {"artist"}, {"artist": "甲"}, [], {})[1]
    assert not write_plan.plan({"track": "3/4"}, set(), {"track": "8"}, [], {})[1]


def test_language_versions_and_names():
    assert not write_plan.plan(
        {"title": "恋曲 (Live)"}, set(), {"title": "恋曲"}, [], {}
    )[1]
    assert not write_plan.plan(
        {"lyrics": "[00:01.00]旧"}, set(), {"lyrics": "新"}, [], {}
    )[1]
    _, values = write_plan.plan(
        {}, set(), {"lyrics": "[00:01.23]聽見愛\n[00:02.31]Hello"}, [], {}
    )
    assert values["lyrics"] == "[00:01.23]听见爱\n[00:02.31]Hello"
    assert not write_plan.plan(
        {"artist": "あい", "title": "聽見愛"}, set(), {}, [], {}
    )[1]
    assert not write_plan.plan({"title": "愛"}, set(), {}, [], {})[1]
    names = write_plan.names(Path("音樂/聽見愛.flac"))
    assert [n["target"] for n in names] == ["音乐", "听见爱.flac"]


def test_pagination_and_duplicate_identity(tmp_path, monkeypatch):
    monkeypatch.delenv("ZMUSIC_SOURCE_ROOT", raising=False)
    monkeypatch.delenv("ZMUSIC_COPY_ROOT", raising=False)
    db = catalog.Catalog(tmp_path)

    def populate(conn):
        for i in range(21):
            catalog._put(conn, SCOPE, str(i), "原曲", {"title": "聽見愛"}, str(i % 20))

    db.run(populate)
    service = make_service(db)
    first = scan(service)
    assert first["more"] and first["rows"][0]["status"] == "身份待核实"
    query = writeback.Request(
        action="page", scope=SCOPE, session=first["session"], after=20
    )
    last = service.execute(query)
    assert len(last["rows"]) == 1 and not last["more"]
    assert last["rows"][0]["status"] == "身份待核实"
    scan(service)
    with pytest.raises(Failure):
        service.execute(query)


@pytest.fixture
def library(tmp_path, monkeypatch):
    root = tmp_path / "music"
    out = tmp_path / "copies"
    root.mkdir()
    out.mkdir()
    source = root / "样本.flac"
    silence(source)
    monkeypatch.setenv("ZMUSIC_SOURCE_ROOT", str(root))
    monkeypatch.setenv("ZMUSIC_COPY_ROOT", str(out))
    monkeypatch.setenv("ZMUSIC_SOURCE_PREFIX", "/旧前缀")
    db = catalog.Catalog(tmp_path)
    identity = digest("/Music/样本.flac", str(source.stat().st_size))
    db.run(catalog._put, SCOPE, "song", "getSong", {"title": "原名"}, identity)
    service = make_service(db)
    return service, db, source, out


def edit(db, key, value):
    state = db.run(enrichment.snapshot, SCOPE, "song")
    cmd = Edit(
        action="edit",
        scope=SCOPE,
        sid="song",
        version=state["version"],
        fields=[key],
        value=value,
    )
    db.run(batch_store.manual, cmd)


def scan(service):
    return service.execute(writeback.Request(action="scan", scope=SCOPE))


def command(report):
    row = report["rows"][0]
    return writeback.Request(
        action="copy",
        scope=SCOPE,
        session=report["session"],
        token=row["token"],
        track=row["id"],
    )


def test_preview_and_copy(library):
    service, db, source, out = library
    original = source.read_bytes()
    for key in ("title", "genre", "composer", "lyricist"):
        edit(db, key, "人工确认")

    def add(db):
        for key, data in (
            ("lyrics", "[00:00.00]测试"),
            ("coverArt", cover()),
            ("artist", "未确认"),
        ):
            db.execute("INSERT INTO online_resources VALUES(?,?)", (digest(data), data))
            event = db.execute(
                "INSERT INTO online_events(track,field,decision,resource,evidence,stamp) VALUES(1,?,?,?, ?,1)",
                (
                    key,
                    "自动" if key == "artist" else "确认",
                    digest(data),
                    '{"id":"song","source":"人工"}',
                ),
            )
            db.execute(
                "INSERT INTO online_current VALUES(1,?,?)", (key, event.lastrowid)
            )

    db.run(add)
    before = db.path.read_bytes()
    report = scan(service)
    assert report["indexed"] == 1 and not list(out.iterdir())
    assert db.path.read_bytes() == before
    request = command(report)
    result = service.execute(request)
    assert service.execute(request) == result
    copied = out / result["folder"] / source.name
    assert copied.with_suffix(".lrc").read_text(encoding="utf8") == "[00:00.00]测试"
    values, _ = copy_tags.read(copied)
    assert (
        "artist" not in values
        and "coverArt" in values
        and values["genre"] == "人工确认"
    )
    assert original == source.read_bytes() and db.path.read_bytes() == before
    edit(db, "title", "已变化")
    with pytest.raises(Failure):
        service.execute(request)
    assert len(list(out.iterdir())) == 1


def test_fail_closed(library, monkeypatch):
    service, db, source, out = library
    edit(db, "title", "新资料")
    request = command(scan(service))
    with pytest.raises(Failure):
        service.execute(request.model_copy(update={"scope": "b" * 64}))
    with monkeypatch.context() as m:
        m.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
        with pytest.raises(Failure):
            service.execute(request)
    with monkeypatch.context() as m:
        m.setattr(copy_tags, "audio_hash", lambda _: next(hashes))
        hashes = iter(["before", "corrupt"])
        with pytest.raises(Failure):
            service.execute(request)
    source.write_bytes(b"changed")
    with pytest.raises(Failure):
        service.execute(request)
    assert not list(out.iterdir())
    monkeypatch.setenv("ZMUSIC_COPY_ROOT", str(source.parent))
    with pytest.raises(Failure):
        scan(service)


def test_snapshot_only(tmp_path, monkeypatch):
    monkeypatch.delenv("ZMUSIC_SOURCE_ROOT", raising=False)
    monkeypatch.delenv("ZMUSIC_COPY_ROOT", raising=False)
    db = catalog.Catalog(tmp_path)
    db.run(catalog._put, SCOPE, "song", "原曲", {"title": "聽見愛"}, "identity")
    service = make_service(db)
    row = scan(service)["rows"][0]
    assert row["changes"][0]["target"] == "听见爱" and "token" not in row


def test_dual_mapping_without_prefix(library, monkeypatch):
    service, db, source, out = library
    monkeypatch.delenv("ZMUSIC_SOURCE_PREFIX")
    local = source.parent / "专辑" / "第二首.flac"
    local.parent.mkdir()
    shutil.copyfile(source, local)
    song = {"path": "/mount/音乐/专辑/第二首.flac", "size": local.stat().st_size}
    db.run(
        catalog._put,
        SCOPE,
        "remote",
        "getSong",
        song,
        digest(song["path"], str(song["size"])),
    )
    edit(db, "title", "本地新名称")
    report = scan(service)
    assert report["indexed"] == 2
    assert [r["origin"] for r in report["rows"]] == [
        "主音乐库 · NAS 本地",
        "主音乐库 · 115 挂载",
    ]
    assert report["rows"][1]["path"] == "专辑/第二首.flac"
    mapping = service.library.rt.cfg.mappings[0]
    mapping.local_enabled = False
    with pytest.raises(Failure):
        service.execute(command(report))
    assert not list(out.iterdir())
    refreshed = scan(service)
    assert "path" not in refreshed["rows"][0]
    assert "115 挂载" in refreshed["rows"][1]["origin"]
    mapping.enabled = False
    assert not any(r.get("path") for r in scan(service)["rows"])


def test_alias_conflict_and_nested_candidates(library):
    service, db, source, _ = library
    key = digest("/mount/音乐/样本.flac", str(source.stat().st_size))
    db.run(catalog._put, SCOPE, "second", "getSong", {"title": "另一记录"}, key)
    assert all(
        "多条曲目" in r["reason"] and "token" not in r for r in scan(service)["rows"]
    )
    nested = source.parent / "Music"
    nested.mkdir()
    shutil.copyfile(source, nested / source.name)
    assert "多个本地文件" in scan(service)["rows"][0]["reason"]


def test_diagnostics(library, monkeypatch):
    service, db, source, _ = library
    origin = "http://example.invalid"
    scope = digest(origin, "tester")
    rt = service.library.rt
    rt.cfg.server = SimpleNamespace(upstream=origin, timeout_seconds=1)
    rt.vault = SimpleNamespace(read=lambda origin, version: ("tester", "test"))
    song = {"path": "/mount/音乐/样本.flac", "size": source.stat().st_size + 1}
    db.run(
        catalog._put,
        scope,
        "song",
        "getSong",
        song,
        digest(song["path"], str(song["size"])),
    )
    auth = AsyncMock(return_value=song)
    monkeypatch.setattr(metadata_overlay, "authorized", auth)
    report = service.execute(writeback.Request(action="scan", scope=scope))
    row = report["rows"][0]
    assert "目录已命中" in row["reason"] and "token" not in row
    auth.assert_not_called()
    cmd = writeback.Diagnose(
        scope=scope, session=report["session"], track=row["id"], saved="a" * 64
    )
    answer = asyncio.run(service.diagnose(cmd))
    assert (
        answer["reason"] == "文件大小不一致"
        and answer["actual"] + 1 == answer["expected"]
    )
    assert answer["relative"] == "样本.flac" and "/mount/" not in str(answer)
    auth.assert_awaited_once()
    rt.vault = SimpleNamespace(read=lambda origin, version: ("other", "test"))
    with pytest.raises(Failure, match="scope_mismatch"):
        asyncio.run(service.diagnose(cmd))
    auth.assert_awaited_once()


def test_diagnosis_does_not_guess(library):
    service, _, source, _ = library
    index = source_match.Index(source.parent, service._rules(), SCOPE)
    for path, reason in (
        ("/Music/不存在.flac", "没有此相对路径"),
        ("/Music2/样本.flac", "未命中"),
        ("/Music/../test.mp3", "格式异常"),
        ("/Music/样本.wav", "不支持"),
    ):
        assert reason in index.explain({"path": path, "size": 12}, None)["reason"]
    assert (
        "资料库记录不一致"
        in index.explain({"path": "/Music/样本.flac", "size": 1}, "old")["reason"]
    )
