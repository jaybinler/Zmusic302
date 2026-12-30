"""检查正式整理工作区容量并分类媒体异常，错误响应不包含文件名或标签值。"""

import errno
import os
import shutil
from contextlib import contextmanager

from mutagen import MutagenError
from PIL import Image

from .settings import Failure

PERMISSION = {errno.EACCES, errno.EPERM}
SPACE = {errno.ENOSPC, getattr(errno, "EDQUOT", -1)}
MEDIA_ERRORS = (
    OSError,
    ValueError,
    MutagenError,
    EOFError,
    TypeError,
    LookupError,
    OverflowError,
    RuntimeError,
    Image.DecompressionBombError,
)


class CopyError(Failure):
    """区分整批应停的公共错误和可跳过的单曲错误。"""

    def __init__(self, stage, reason, hint, *, shared=True, number=None):
        self.detail = {
            "stage": stage,
            "reason": reason,
            "hint": hint,
            "stop": shared,
            "errno": number,
        }
        super().__init__(409, f"{stage}失败 · {reason}。{hint}")


def _problem(stage, exc, shared, source):
    number = getattr(exc, "errno", None)
    if number is None and exc.args and isinstance(exc.args[0], OSError):
        number = exc.args[0].errno
    reason = f"{os.strerror(number)} (Errno {number})" if number else type(exc).__name__
    if number in SPACE:
        shared = True
        hint = "请检查 music_bak 所在存储的剩余空间和配额"
    elif number == errno.EROFS:
        shared = True
        hint = (
            "在极空间 Docker 的文件夹路径中取消工作目录的只读选项，检查存储卷是否只读"
        )
    elif number in PERMISSION or isinstance(exc, PermissionError):
        shared = not source
        hint = (
            "请核对该原曲的读取权限，保留原曲只读挂载"
            if source
            else "请在极空间中检查工作目录对下方运行 UID/GID 的创建、写入、重命名和删除权限及 ACL"
        )
    elif number == errno.EIO:
        shared = True
        hint = "存储读写异常，请检查 NAS 磁盘和挂载状态"
    elif number == errno.ENAMETOOLONG:
        hint = "请检查文件名和路径长度"
    elif shared:
        hint = "请检查工作目录挂载及访问权限，修复后重新检测"
    else:
        hint = "请检查该曲的格式、标签和文件状态，原件未改动"
    return CopyError(stage, reason, hint, shared=shared, number=number)


@contextmanager
def step(stage, *, shared=False, source=False):
    """将已知文件和媒体异常转换为可公开的阶段信息，保留已有业务错误。"""
    try:
        yield
    except MEDIA_ERRORS as exc:
        raise _problem(stage, exc, shared, source) from None


def ensure_space(out, required):
    """使用当前文件系统容量检查预计空间，实际写入时仍处理配额异常。"""
    with step("检查工作空间", shared=True):
        free = shutil.disk_usage(out).free
        if free < required:
            raise CopyError(
                "检查工作空间", "工作目录空间不足", "请释放空间或减少本次选择的曲目"
            )
        return free
