"""0.4.34.2 极空间回收站、排他创建以及 NAS 诊断回归。"""

# ruff: noqa: F811 - pytest 复用现有临时资料库 fixture
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_release_0434 import _cmd, _confirm, setup_track  # noqa: F401
from test_writeback import library  # noqa: F401

from zmusic import drive_check, original_diagnostics, original_store, originals
from zmusic.settings import Failure


def _event(out):
    with closing(sqlite3.connect(out.parent / "originals.db")) as db:
        return db.execute(
            "SELECT status FROM operations ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]


def _forbid_links(monkeypatch):
    monkeypatch.setattr(os, "link", Mock(side_effect=AssertionError("不应创建硬链接")))


def test_backup_and_added_lyrics_without_link(setup_track, monkeypatch):
    service, _, source, out, _ = setup_track
    side = source.with_suffix(".lrc")
    side.write_bytes(b"first")
    _forbid_links(monkeypatch)
    first = original_store.pair(source)
    originals.execute(service, _confirm(service, _cmd(service)), "admin")
    assert original_store.pair(out / source.name) == first
    assert all(p.stat().st_nlink == 1 for p in out.iterdir())
    fresh = source.parent / "added.lrc"
    original_store._replace(side, fresh, None, first["lrc"])
    assert fresh.read_bytes() == b"first" and fresh.stat().st_nlink == 1
    assert side.read_bytes() == b"first"


@pytest.mark.parametrize("suffix", [".flac", ".lrc"])
def test_recycle_bin_link_rejected(setup_track, monkeypatch, suffix):
    service, _, source, out, _ = setup_track
    source.with_suffix(".lrc").write_bytes(b"first")
    target = (out / source.name).with_suffix(suffix)
    before = original_store.pair(source)
    lstat = Path.lstat

    def retained(path):
        result = lstat(path)
        if path == target:
            data = list(result)
            data[3] = 2
            return os.stat_result(data)
        return result

    monkeypatch.setattr(Path, "lstat", retained)
    with pytest.raises(Failure, match="硬链接数 2") as failed:
        originals.execute(service, _confirm(service, _cmd(service)), "admin")
    assert target.name in failed.value.code and "首次备份" in failed.value.code
    assert _event(out) == "首次备份未完成"
    assert not original_store.registry(out.parent / "originals.db")
    assert original_store.pair(source) == before
    monkeypatch.setattr(Path, "lstat", lstat)
    with pytest.raises(Failure, match="已占用且未登记"):
        _confirm(service, _cmd(service))
    assert target.read_bytes() == source.with_suffix(suffix).read_bytes()


@pytest.mark.parametrize("interrupted", [True, False])
def test_incomplete_backup_blocks_retry(setup_track, monkeypatch, interrupted):
    service, _, source, out, _ = setup_track
    before = source.read_bytes()
    target = out / source.name
    cmd = _confirm(service, _cmd(service))

    class Shutdown(BaseException):
        pass

    def interrupt(reader, writer, *_):
        writer.write(reader.read(16))
        if interrupted:
            raise Shutdown()
        raise OSError(28, "disk full")

    monkeypatch.setattr(original_store.shutil, "copyfileobj", interrupt)
    with pytest.raises(Shutdown if interrupted else Failure):
        originals.execute(service, cmd, "admin")
    assert _event(out) == ("首次备份中" if interrupted else "首次备份未完成")
    assert target.read_bytes() == before[:16] and source.read_bytes() == before
    assert not original_store.registry(out.parent / "originals.db")
    with pytest.raises(Failure, match="已占用且未登记"):
        _confirm(service, _cmd(service))
    assert target.read_bytes() == before[:16]


def test_backup_race_preserves_external_file(setup_track, monkeypatch):
    service, _, source, out, _ = setup_track
    first = source.read_bytes()
    copy = original_store._copy

    def occupy(src, dst, expected):
        dst.write_bytes(b"external")
        copy(src, dst, expected)

    monkeypatch.setattr(original_store, "_copy", occupy)
    with pytest.raises(Failure, match="禁止覆盖"):
        originals.execute(service, _confirm(service, _cmd(service)), "admin")
    assert (out / source.name).read_bytes() == b"external"
    assert source.read_bytes() == first and not original_store.registry(
        out.parent / "originals.db"
    )


def test_diagnostics_no_cloud_no_catalog_writes(setup_track, monkeypatch):
    service, _, source, out, _ = setup_track
    first = source.read_bytes()
    cmd = _cmd(service, "inspect")
    monkeypatch.setattr(original_diagnostics, "_mount", lambda _: "zfuse.zfsv3")
    with monkeypatch.context() as patch:
        patch.setattr(
            original_diagnostics.tempfile,
            "TemporaryDirectory",
            Mock(side_effect=AssertionError("只读")),
        )
        result = originals.execute(service, cmd, "admin")
    assert result["checks"] == [] and result["rows"][0]["fs"] == "zfuse.zfsv3"
    assert result["rows"][1]["links"] == 1 and result["rows"][2]["missing"]
    _forbid_links(monkeypatch)
    report = originals.execute(
        service, cmd.model_copy(update={"action": "probe"}), "admin"
    )
    assert len(report["checks"]) == 2 and all(c["ok"] for c in report["checks"])
    assert not list(out.iterdir()) and list(source.parent.iterdir()) == [source]
    assert source.read_bytes() == first and not (out.parent / "originals.db").exists()
    drive_check.inspect.assert_not_awaited()
    (out / source.name).write_bytes(first)
    assert "禁止覆盖" in originals.execute(service, cmd, "admin")["backup"]
    with pytest.raises(Failure, match="未登记"):
        _confirm(service, _cmd(service))


@pytest.mark.parametrize("folder", [True, False])
def test_permission_stage(setup_track, monkeypatch, folder):
    service, _, source, out, _ = setup_track
    original = os.access

    def access(path, mode):
        if path == (source.parent if folder else source) and mode & os.W_OK:
            return False
        return original(path, mode)

    monkeypatch.setattr(os, "access", access)
    with pytest.raises(Failure, match="专辑目录" if folder else "音频不可写"):
        _confirm(service, _cmd(service))
    assert not list(out.iterdir())


def test_mount_uses_longest_prefix(monkeypatch):
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda *a, **kw: (
            "1 0 0:1 / / rw - rootfs rootfs rw\n2 1 0:2 / /music-write rw - zfuse.zfsv3 fs rw"
        ),
    )
    assert original_diagnostics._mount(Path("/music-write/专辑")) == "zfuse.zfsv3"


@pytest.mark.parametrize("external", [True, False])
def test_new_lyrics_failed_copy(tmp_path, monkeypatch, external):
    src = tmp_path / "verified.lrc"
    dst = tmp_path / "song.lrc"
    src.write_bytes(b"new lyrics")
    expected = original_store._hash(src)

    def broken(reader, writer, *_):
        writer.write(b"external" if external else reader.read(3))
        raise OSError(28, "disk full")

    monkeypatch.setattr(original_store.shutil, "copyfileobj", broken)
    with pytest.raises(Failure, match="排他创建 LRC"):
        original_store._replace(src, dst, None, expected)
    if external:
        assert dst.read_bytes() == b"external"
    else:
        assert not dst.exists()
    assert src.read_bytes() == b"new lyrics"
