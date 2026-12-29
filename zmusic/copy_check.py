"""仅在副本目录中检查当前身份的实际能力，错误响应不包含文件名或标签值。"""

import errno
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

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
            "在极空间 Docker 的文件夹路径中取消副本目录的只读选项，检查存储卷是否只读"
        )
    elif number in PERMISSION or isinstance(exc, PermissionError):
        shared = not source
        hint = (
            "请核对该原曲的读取权限，保留原曲只读挂载"
            if source
            else "请在极空间中检查副本目录对下方运行 UID/GID 的创建、写入、重命名和删除权限及 ACL"
        )
    elif number == errno.EIO:
        shared = True
        hint = "存储读写异常，请检查 NAS 磁盘和挂载状态"
    elif number == errno.ENAMETOOLONG:
        hint = "请检查文件名和路径长度"
    elif shared:
        hint = "请检查副本目录挂载及访问权限，修复后重新检测"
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
    with step("检查副本空间", shared=True):
        free = shutil.disk_usage(out).free
        if free < required:
            raise CopyError(
                "检查副本空间", "副本目录空间不足", "请释放空间或减少本次选择的曲目"
            )
        return free


def _mounted(out):
    try:
        lines = Path("/proc/self/mountinfo").read_text(errors="replace").splitlines()
        return any(
            len(line.split()) > 4 and line.split()[4].replace(r"\040", " ") == str(out)
            for line in lines
        )
    except OSError:
        return None


def probe(out, required=0):
    """创建独立随机目录并模拟副本发布，只清理本次生成的测试资源。"""
    info = {
        "ok": False,
        "uid": getattr(os, "geteuid", lambda: None)(),
        "gid": getattr(os, "getegid", lambda: None)(),
        "steps": [],
    }
    stage = "检查副本挂载"
    try:
        if out is None:
            raise CopyError(
                stage,
                "未配置 ZMUSIC_COPY_ROOT",
                "请把独立可写目录挂载至 /music-copies 并设置 ZMUSIC_COPY_ROOT",
            )
        info["path"] = str(out)
        st = out.stat()
        info.update(
            owner=st.st_uid,
            group=st.st_gid,
            mode=f"{stat.S_IMODE(st.st_mode):04o}",
            mounted=_mounted(out),
        )
        if hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"):
            info["readonly"] = bool(os.statvfs(out).f_flag & os.ST_RDONLY)
        info["free"] = ensure_space(out, 0)
        if info.get("readonly"):
            raise OSError(errno.EROFS, "readonly")
        if info["free"] < required:
            raise CopyError(
                "检查副本空间", "副本目录空间不足", "请释放空间或减少本次选择的曲目"
            )
        info["steps"].append(stage)
        stage = "创建临时目录"
        with tempfile.TemporaryDirectory(prefix=".probe-", dir=out) as tmp:
            folder = Path(tmp)
            file = folder / "probe"
            info["steps"].append(stage)
            stage = "写入测试文件"
            with file.open("xb") as stream:
                stream.write(b"ZMusic-302")
                stream.flush()
                os.fsync(stream.fileno())
            info["steps"].append(stage)
            stage = "回读测试文件"
            if file.read_bytes() != b"ZMusic-302":
                raise OSError(errno.EIO, "probe")
            info["steps"].append(stage)
            stage = "创建测试结果目录"
            with tempfile.TemporaryDirectory(
                prefix="verified-probe-", dir=out
            ) as target:
                stage = "重命名测试目录"
                moved = Path(target) / "music"
                folder.rename(moved)
                info["steps"].append(stage)
                stage = "删除测试文件和目录"
                (moved / "probe").unlink()
                moved.rmdir()
        info["steps"].append(stage)
        info["ok"] = True
    except CopyError as exc:
        info["problem"] = exc.detail
    except OSError as exc:
        info["problem"] = _problem(stage, exc, True, False).detail
    return info
