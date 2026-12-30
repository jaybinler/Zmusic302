"""正式整理共用的工作区容量、媒体错误及数据保护。"""

import errno
from types import SimpleNamespace

import pytest

from zmusic import copy_check


def test_workspace_capacity(tmp_path, monkeypatch):
    monkeypatch.setattr(
        copy_check.shutil, "disk_usage", lambda _: SimpleNamespace(free=5)
    )
    assert copy_check.ensure_space(tmp_path, 5) == 5
    with pytest.raises(copy_check.CopyError, match="空间不足"):
        copy_check.ensure_space(tmp_path, 6)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "exc,shared",
    [
        (PermissionError(errno.EACCES, "private", "secret-path"), True),
        (ValueError("private"), False),
    ],
)
def test_safe_errors(exc, shared):
    with pytest.raises(copy_check.CopyError) as error, copy_check.step("核验工作文件"):
        raise exc
    assert error.value.detail["stop"] is shared
    assert "private" not in error.value.code and "secret-path" not in error.value.code
