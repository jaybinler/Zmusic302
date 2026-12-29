"""副本目录诊断、单曲失败隔离和原件保护。"""

import errno
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from zmusic import copy_check, copy_tags, writeback
from zmusic.settings import Failure


def test_probe_isolated(tmp_path, monkeypatch):
    source = tmp_path / "source"
    out = tmp_path / "copies"
    for folder in (source, out):
        folder.mkdir()
        (folder / "keep").write_bytes(b"keep")
    monkeypatch.setenv("ZMUSIC_SOURCE_ROOT", str(source))
    monkeypatch.setenv("ZMUSIC_COPY_ROOT", str(out))
    service = writeback.Service(SimpleNamespace(restoring=False))
    cmd = writeback.Request(action="probe", scope="a" * 64)
    result = service.execute(cmd)
    assert result["ok"] and result["free"] > 0
    assert {"mode", "owner", "group", "uid", "gid"} <= result.keys()
    assert result["steps"][-1] == "删除测试文件和目录"
    for folder in (source, out):
        assert list(folder.iterdir()) == [folder / "keep"]
        assert (folder / "keep").read_bytes() == b"keep"
    monkeypatch.setenv("ZMUSIC_COPY_ROOT", str(source))
    with pytest.raises(Failure):
        service.execute(cmd)
    monkeypatch.delenv("ZMUSIC_COPY_ROOT")
    assert not service.execute(cmd)["ok"]


@pytest.mark.parametrize("number", [errno.EACCES, errno.EROFS, errno.ENOSPC])
def test_probe_denied(tmp_path, monkeypatch, number):
    monkeypatch.setattr(
        tempfile, "mkdtemp", Mock(side_effect=OSError(number, "private", "secret-path"))
    )
    result = copy_check.probe(tmp_path)
    failure = result["problem"]
    assert not result["ok"] and failure["stop"]
    assert failure["errno"] == number and failure["stage"] == "创建临时目录"
    assert "secret-path" not in str(failure)
    assert not list(tmp_path.iterdir())


def test_no_space_before_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "disk_usage", lambda p: SimpleNamespace(free=5))
    report = copy_check.probe(tmp_path, 6)
    assert report["problem"]["stage"] == "检查副本空间"
    assert not list(tmp_path.iterdir())


def test_publish_denied_cleanup(tmp_path, monkeypatch):
    src = tmp_path / "source.mp3"
    src.write_bytes(b"original")
    out = tmp_path / "copies"
    out.mkdir()
    monkeypatch.setattr(
        Path, "rename", Mock(side_effect=PermissionError(errno.EACCES, "private"))
    )
    assert copy_check.probe(out)["problem"]["stage"] == "重命名测试目录"
    monkeypatch.setattr(copy_tags, "write_copy", lambda *_: None)
    with pytest.raises(copy_check.CopyError) as exc:
        writeback._stage(src, out, {}, 1, lambda: None)
    assert exc.value.detail["stage"] == "重命名并发布副本"
    assert exc.value.detail["stop"]
    assert not list(out.iterdir()) and src.read_bytes() == b"original"


def test_media_failure_is_local(tmp_path, monkeypatch):
    src = tmp_path / "sample.mp3"
    src.write_bytes(b"original")
    out = tmp_path / "copies"
    out.mkdir()
    monkeypatch.setattr(copy_tags, "audio_hash", Mock(return_value="hash"))
    monkeypatch.setattr(
        copy_tags,
        "read",
        Mock(side_effect=[({}, set()), ({"title": "private"}, set())]),
    )
    monkeypatch.setattr(copy_tags, "_load", Mock())
    monkeypatch.setattr(copy_tags, "_save", Mock())
    with pytest.raises(copy_check.CopyError) as exc:
        writeback._stage(src, out, {}, 1, lambda: None)
    assert exc.value.detail["stage"] == "回读标签"
    assert not exc.value.detail["stop"]
    assert "private" not in exc.value.code
    assert not list(out.iterdir()) and src.read_bytes() == b"original"
