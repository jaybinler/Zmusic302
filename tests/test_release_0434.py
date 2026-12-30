"""仅使用临时目录和模拟云端，覆盖 NAS 切换、复用与补偿。"""

import asyncio
import os
from unittest.mock import AsyncMock

import pytest
from test_writeback import SCOPE, edit, library, make_service, scan  # noqa: F401

from zmusic import copy_tags, drive_check, original_store, originals
from zmusic.settings import Failure
from zmusic.storage import digest


@pytest.fixture
def setup_track(library, monkeypatch):  # noqa: F811
    service, db, source, out = library
    monkeypatch.setenv("ZMUSIC_WRITE_ROOT", str(source.parent))
    edit(db, "title", "确认标题")
    cloud = {
        "account": "a",
        "root": "/音乐",
        "audio": {
            "id": "3",
            "pc": "code",
            "sha": original_store.pair(source)["audio"],
            "size": source.stat().st_size,
        },
        "lrc": None,
    }
    monkeypatch.setattr(drive_check, "inspect", AsyncMock(return_value=cloud))
    return service, db, source, out, cloud


def _cmd(service, action="write"):
    report = scan(service)
    row = report["rows"][0]
    return originals.Command(
        scope=SCOPE,
        track=row["id"],
        action=action,
        session=report["session"],
        token=row.get("token", ""),
    )


def _confirm(service, cmd):
    result = originals.execute(service, cmd, "admin")
    return cmd.model_copy(update={"ticket": result["ticket"]})


def _readonly_lrc(monkeypatch, side):
    access = os.access

    def permitted(path, mode, **kwargs):
        if path == side and mode & os.W_OK:
            return False
        return access(path, mode, **kwargs)

    monkeypatch.setattr(os, "access", permitted)


def test_write_reuse_restore(setup_track, monkeypatch):
    service, db, source, out, _cloud = setup_track
    first = source.read_bytes()
    side = source.with_suffix(".lrc")
    side.write_bytes(b"original")
    _readonly_lrc(monkeypatch, side)
    before = side.stat()
    backup = out / source.name
    command = _confirm(service, _cmd(service))
    assert not list(out.iterdir()) and not (out.parent / "originals.db").exists()
    assert "待同步" in originals.execute(service, command, "admin")["message"]
    assert copy_tags.read(source)[0]["title"] == "确认标题"
    assert (
        backup.read_bytes() == first
        and backup.with_suffix(".lrc").read_bytes() == b"original"
    )
    with pytest.raises(Failure):
        originals.execute(service, command, "admin")
    stamp = backup.stat().st_mtime_ns
    edit(db, "genre", "流行")
    service = make_service(db)
    originals.execute(service, _confirm(service, _cmd(service)), "admin")
    assert copy_tags.read(source)[0]["genre"] == "流行"
    assert backup.stat().st_mtime_ns == stamp
    originals.execute(service, _confirm(service, _cmd(service, "restore")), "admin")
    assert source.read_bytes() == backup.read_bytes() == first
    assert side.read_bytes() == b"original"
    assert side.stat().st_ino == before.st_ino
    assert side.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize(
    "mode",
    ["cloud", "ticket", "existing", "tamper", "race", "mount", "missing", "space"],
)
def test_refuse_conflict(setup_track, mode, monkeypatch):
    service, _db, source, out, cloud = setup_track
    original = source.read_bytes()
    cmd = _cmd(service)
    if mode == "cloud":
        cloud["audio"]["sha"] = "a" * 40
    if mode == "ticket":
        cmd = _confirm(service, cmd)
        cloud["audio"]["id"] = "other"
    if mode == "existing":
        (out / source.name).write_bytes(original)
    if mode == "mount":
        monkeypatch.delenv("ZMUSIC_WRITE_ROOT")
    if mode == "space":
        monkeypatch.setattr(
            original_store,
            "ensure_space",
            lambda *_: drive_check.require(False, "空间不足"),
        )
    if mode == "race":
        cmd = _confirm(service, cmd)
        source.write_bytes(original + b"x")
        original = source.read_bytes()
    if mode in ("tamper", "missing"):
        originals.execute(service, _confirm(service, cmd), "admin")
        original = source.read_bytes()
        cmd = _cmd(service, "restore")
        if mode == "tamper":
            (out / source.name).write_bytes(b"changed")
        else:
            (out / source.name).unlink()
    with pytest.raises(Failure):
        originals.execute(service, cmd, "admin")
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    "action,values,first,blocked",
    [
        ("write", {"lyrics": "原歌词"}, None, False),
        ("write", {"lyrics": "新歌词"}, None, True),
        ("restore", {}, "旧歌词", True),
        ("restore", {}, None, True),
    ],
)
def test_readonly_lrc_changes(setup_track, monkeypatch, action, values, first, blocked):
    _, _, source, out, _ = setup_track
    side = source.with_suffix(".lrc")
    side.write_bytes("原歌词".encode())
    _readonly_lrc(monkeypatch, side)
    backup = out / source.name
    record = None
    if action == "restore":
        backup.write_bytes(source.read_bytes())
        if first:
            backup.with_suffix(".lrc").write_bytes(first.encode())
        record = {
            "first": original_store.pair(backup),
            "current": original_store.pair(source),
        }
    if blocked:
        with pytest.raises(Failure, match="NAS 歌词不可写"):
            original_store.check(
                source, backup, record, 0, action=action, values=values
            )
    else:
        assert original_store.check(
            source, backup, record, 0, action=action, values=values
        ) == original_store.pair(source)
    assert side.read_bytes() == "原歌词".encode()


@pytest.mark.parametrize("fail", [True, False])
def test_lrc_and_rollback(setup_track, monkeypatch, fail):
    service, db, source, out, cloud = setup_track
    cloud["audio"] = None
    first = source.read_bytes()
    side = source.with_suffix(".lrc")

    def add(conn):
        conn.execute(
            "INSERT INTO online_resources VALUES(?,?)",
            (digest("[00:00.00]歌词"), "[00:00.00]歌词"),
        )
        event = conn.execute(
            """INSERT INTO online_events(track,field,decision,resource,evidence,stamp) VALUES(1,'lyrics','确认',?,'{"id":"song","source":"人工"}',1)""",
            (digest("[00:00.00]歌词"),),
        )
        conn.execute(
            "INSERT INTO online_current VALUES(1,'lyrics',?)", (event.lastrowid,)
        )

    db.run(add)
    command = _confirm(service, _cmd(service))
    if fail:
        replace = original_store._replace

        def broken(src, dst, prior, expected):
            if dst == side:
                raise OSError
            replace(src, dst, prior, expected)

        monkeypatch.setattr(original_store, "_replace", broken)
        with pytest.raises(Failure):
            originals.execute(service, command, "admin")
    else:
        originals.execute(service, command, "admin")
        assert "歌词" in side.read_text(encoding="utf8")
        originals.execute(service, _confirm(service, _cmd(service, "restore")), "admin")
    assert source.read_bytes() == first and not side.exists()
    assert (out / source.name).read_bytes() == first


def test_cloud_incomplete_duplicate(monkeypatch):
    row = {"n": "a", "cid": "1", "fid": "2"}
    page = {"state": True, "offset": 0, "cid": "1", "count": 2, "data": [row]}
    monkeypatch.setattr(drive_check.cloud, "_json", AsyncMock(return_value=page))
    with pytest.raises(Failure):
        asyncio.run(drive_check.listing(None, 1))
    with pytest.raises(Failure):
        drive_check.unique([row, row], "a", True)


def test_rename_after_scan_reuses_first(setup_track):
    service, db, source, out, _ = setup_track
    first = source.read_bytes()
    originals.execute(service, _confirm(service, _cmd(service)), "admin")
    renamed = source.rename(source.with_name("新名称.flac"))

    def update(conn):
        conn.execute(
            "UPDATE tracks SET identity=? WHERE sid='song'",
            (digest("/Music/新名称.flac", str(renamed.stat().st_size)),),
        )

    db.run(update)
    command = _confirm(service, _cmd(service, "restore"))
    result = originals.execute(service, command, "admin")
    assert result["backup"] == source.name
    assert renamed.read_bytes() == first and not (out / renamed.name).exists()


def test_disappeared_stage_preserves_audio(tmp_path):
    target = tmp_path / "a.mp3"
    target.write_bytes(b"first")
    with pytest.raises(Failure):
        original_store._replace(
            tmp_path / "missing", target, original_store.pair(target)["audio"], "a" * 40
        )
    assert target.read_bytes() == b"first"


def test_cloud_recheck_before_switch(setup_track, monkeypatch):
    service, _db, source, out, cloud = setup_track
    first = source.read_bytes()
    cmd = _confirm(service, _cmd(service))
    monkeypatch.setattr(
        drive_check,
        "inspect",
        AsyncMock(side_effect=[cloud, {**cloud, "account": "changed"}]),
    )
    with pytest.raises(Failure):
        originals.execute(service, cmd, "admin")
    assert source.read_bytes() == first == (out / source.name).read_bytes()


def test_shared_lyrics_fail_closed(setup_track):
    service, _db, source, out, _ = setup_track
    source.with_suffix(".lrc").write_bytes(b"lyrics")
    source.with_suffix(".mp3").write_bytes(b"other")
    with pytest.raises(Failure):
        _confirm(service, _cmd(service))
    assert not list(out.iterdir())


def test_cloud_backup_occupied(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    monkeypatch.setattr(
        drive_check.cloud, "_authorize", AsyncMock(return_value=("cookie", 1))
    )
    monkeypatch.setattr(
        drive_check, "_lookup", AsyncMock(side_effect=[None, {"id": "backup"}])
    )
    with pytest.raises(Failure):
        asyncio.run(
            drive_check.inspect(
                SimpleNamespace(tgtodrive=None), "/音乐", Path("曲.mp3")
            )
        )


def test_mp3_size_change_survives_restart(tmp_path, monkeypatch):
    from zmusic import catalog, drive_trial

    root = tmp_path / "music"
    folder = root / "歌手" / "专辑"
    folder.mkdir(parents=True)
    backup = tmp_path / "music_bak"
    backup.mkdir()
    source = folder / drive_trial.FILE
    source.write_bytes(drive_trial.SAMPLE)
    rel = source.relative_to(root).as_posix()
    for name in ("ZMUSIC_SOURCE_ROOT", "ZMUSIC_WRITE_ROOT"):
        monkeypatch.setenv(name, str(root))
    monkeypatch.setenv("ZMUSIC_BACKUP_ROOT", str(backup))
    monkeypatch.delenv("ZMUSIC_COPY_ROOT", raising=False)
    cloud = {
        "account": "same",
        "root": "/音乐",
        "audio": {
            "id": "1",
            "pc": "p",
            "sha": drive_trial.SHA,
            "size": len(drive_trial.SAMPLE),
        },
        "lrc": None,
    }
    monkeypatch.setattr(drive_check, "inspect", AsyncMock(return_value=cloud))
    db = catalog.Catalog(tmp_path)
    db.run(
        catalog._put,
        SCOPE,
        "song",
        "getSong",
        {"title": "原名"},
        digest("/Music/" + rel, str(source.stat().st_size)),
    )
    edit(db, "title", "写入后的标题")
    service = make_service(db)
    originals.execute(service, _confirm(service, _cmd(service)), "admin")
    assert source.stat().st_size != len(drive_trial.SAMPLE)
    assert copy_tags.read(source)[0]["title"] == "写入后的标题"
    service = make_service(db)
    assert scan(service)["rows"][0]["originalStatus"] == "NAS 已写入 · 115 待同步"
    originals.execute(service, _confirm(service, _cmd(service, "restore")), "admin")
    assert source.read_bytes() == (backup / rel).read_bytes() == drive_trial.SAMPLE
