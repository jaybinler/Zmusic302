"""Docker 专用入口。隔离启动，不以 root 导入应用或第三方模块。"""

import ctypes
import errno
import os
import re
import stat
import sys
from collections import Counter
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

_AUDIO = (".mp3", ".flac", ".m4a", ".lrc")
_SKIP = {
    "music_bak",
    "music-copies",
    "@eadir",
    "#recycle",
    "$recycle.bin",
    "lost+found",
}
_PR_SET_NO_NEW_PRIVS = 38
# Linux capability 位号依次为 CHOWN、FOWNER、SETGID、SETUID。
_REQUIRED = sum(1 << bit for bit in (0, 3, 6, 7))


def _identity():
    ids = tuple(int(os.environ.get(key, "10001")) for key in ("PUID", "PGID"))
    if not all(0 < n < 2**31 for n in ids):
        raise ValueError("PUID / PGID 必须为非 root 正整数")
    return ids


def _status():
    items = dict(
        line.split(":", 1)
        for line in Path("/proc/self/status").read_text().splitlines()
        if ":" in line
    )
    return {
        key: int(items[key], 16)
        for key in ("CapInh", "CapEff", "CapPrm", "CapAmb", "NoNewPrivs")
    }


def _no_privileges():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "无法禁止后续提权")


def _drop(uid, gid):
    os.setgroups([])
    os.setresgid(gid, gid, gid)
    os.setresuid(uid, uid, uid)
    if os.getgroups() or os.getresuid() != (uid,) * 3 or os.getresgid() != (gid,) * 3:
        raise RuntimeError("运行身份切换失败")


def _verify():
    info = _status()
    if (
        not info.pop("NoNewPrivs")
        or any(info.values())
        or 0 in os.getresuid()
        or 0 in os.getresgid()
    ):
        raise RuntimeError("降权校验失败，拒绝启动")


def _mounts(lines):
    mounts = {}
    for line in lines:
        fields = line.split()
        root, path = (
            re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), s) for s in fields[3:5]
        )
        mounts[path] = (
            int(fields[0]),
            fields[2],
            PurePosixPath(root),
            fields[5].split(","),
        )
    return mounts


def _validate(mounts, source, write, backup):
    # 仅允许专用、独立的顶层挂载点，不接受任意容器内路径。
    if (
        write != "/music-write"
        or source != "/music-source"
        or backup not in {"/music_bak", "/music-copies"}
    ):
        raise ValueError(
            "自动授权需要 /music-source、/music-write 及 /music_bak 或 /music-copies"
        )
    if any(path not in mounts for path in (source, write, backup)):
        raise ValueError("缺少独立挂载点")
    mid, dev, base, flags = mounts[write]
    if (
        mounts[source][1:3] != (dev, base)
        or "rw" not in flags
        or "rw" not in mounts[backup][3]
    ):
        raise ValueError("原曲映射不同或原曲、备份卷只读")
    if base == PurePosixPath("/") or any(s.casefold() in _SKIP for s in base.parts):
        raise ValueError("禁止授权整个文件系统或备份目录")
    for path, (_, device, root, _) in mounts.items():
        if path in (write, source) or device != dev:
            continue
        if root.is_relative_to(base) or (
            path in {backup, "/data", "/config", "/run/secrets"}
            and base.is_relative_to(root)
        ):
            raise ValueError("音乐挂载与其他数据卷重叠")
    return mid


def _new_mode(meta, uid, gid):
    """保留属主和其他用户权限，仅为缺权对象补充必要的位。"""
    directory = stat.S_ISDIR(meta.st_mode)
    mode = stat.S_IMODE(meta.st_mode)
    if (
        not directory
        and (
            not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or mode & stat.S_ISGID
        )
    ) or mode & stat.S_ISUID:
        return None
    need = 7 if directory else 6
    owner = meta.st_uid == uid
    shift = 6 if owner else 3 if meta.st_gid == gid else 0
    if ((mode >> shift) & need) == need:
        return None
    return (meta.st_gid if owner else gid, mode | (need << (6 if owner else 3)))


def _repair(fd, meta, uid, gid, counts):
    update = _new_mode(meta, uid, gid)
    if not update:
        counts["跳过"] += 1
        return
    group, mode = update
    # 避免改变已有扩展 ACL 的掩码或带文件能力的对象。
    try:
        attrs = os.listxattr(fd)
    except OSError as exc:
        if exc.errno != errno.ENOTSUP:
            raise
        attrs = []
    if {"system.posix_acl_access", "security.capability"}.intersection(attrs):
        counts["需复核"] += 1
        return
    current = os.fstat(fd)
    if (current.st_ctime_ns, current.st_nlink) != (meta.st_ctime_ns, meta.st_nlink):
        counts["需复核"] += 1
        return
    if group != meta.st_gid:
        os.fchown(fd, -1, group)
    try:
        os.fchmod(fd, mode)
        actual = os.fstat(fd)
        if (actual.st_uid, actual.st_gid, stat.S_IMODE(actual.st_mode)) != (
            meta.st_uid,
            group,
            mode,
        ):
            raise OSError("文件系统未保留授权结果")
    except OSError:
        # 仅回退当前描述符，绝不按路径重新打开文件。
        try:
            if group != meta.st_gid:
                os.fchown(fd, -1, meta.st_gid)
            os.fchmod(fd, stat.S_IMODE(meta.st_mode))
        except OSError as err:
            raise RuntimeError("权限回退失败，停止初始化，请核对文件系统") from err
        raise
    counts["修复目录" if stat.S_ISDIR(meta.st_mode) else "修复文件"] += 1


def _mount_id(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise ValueError("无法核验挂载身份")


@contextmanager
def _open(path, parent=None, *, directory=True):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _walk(fd, mid, ids, counts, depth=0):
    """逐层固定目录描述符，只处理同一挂载内的媒体及其父目录。"""
    found = False
    with os.scandir(fd) as entries:
        for entry in entries:
            name = entry.name.casefold()
            if name.startswith(".") or name in _SKIP:
                counts["跳过"] += 1
                continue
            try:
                before = entry.stat(follow_symlinks=False)
                directory = stat.S_ISDIR(before.st_mode)
                if not directory and not (
                    name.endswith(_AUDIO)
                    and stat.S_ISREG(before.st_mode)
                    and before.st_nlink == 1
                ):
                    counts["跳过"] += 1
                    continue
                if directory and depth >= 128:
                    counts["需复核"] += 1
                    continue
                with _open(entry.name, fd, directory=directory) as child:
                    meta = os.fstat(child)
                    if not os.path.samestat(before, meta) or _mount_id(child) != mid:
                        counts["跳过"] += 1
                        continue
                    if directory and not _walk(child, mid, ids, counts, depth + 1):
                        continue
                    found = True
                    _repair(child, meta, *ids, counts)
            except OSError as exc:
                counts["失败"] += 1
                if counts["失败"] <= 5:
                    print(f"[权限初始化] {entry.name!r} · {exc}", flush=True)
    return found


def _initialize(ids):
    source, write, backup = (
        os.environ.get("ZMUSIC_" + key + "_ROOT", "")
        for key in ("SOURCE", "WRITE", "BACKUP")
    )
    backup = backup or os.environ.get("ZMUSIC_COPY_ROOT", "")
    mounts = _mounts(Path("/proc/self/mountinfo").read_text().splitlines())
    mid = _validate(mounts, source, write, backup)
    counts = Counter({"修复目录": 0, "修复文件": 0, "跳过": 0, "需复核": 0, "失败": 0})
    with _open(write) as fd, _open(source) as src, _open(backup) as bak:
        meta = os.fstat(fd)
        if (
            _mount_id(fd) != mid
            or not os.path.samestat(meta, os.fstat(src))
            or os.path.samestat(meta, os.fstat(bak))
            or _mount_id(bak) != mounts[backup][0]
        ):
            raise ValueError("挂载身份不一致")
        if _walk(fd, mid, ids, counts):
            _repair(fd, meta, *ids, counts)
    print("[权限初始化]", dict(counts), flush=True)


def main(args):
    """启动时才处理授权；健康检查和覆盖命令仅降权，绝不扫描。"""
    auto = os.environ.get("ZMUSIC_AUTO_PERMISSIONS", "0")
    if auto not in ("0", "1"):
        raise ValueError("ZMUSIC_AUTO_PERMISSIONS 仅接受 0 或 1")
    initialize = auto == "1" and args == ["python", "-m", "zmusic"]
    _no_privileges()
    if os.getuid() == 0:
        ids = _identity()
        if initialize:
            if _status()["CapEff"] & _REQUIRED != _REQUIRED:
                raise RuntimeError("请核对 CHOWN、FOWNER、SETGID、SETUID")
            _initialize(ids)
        _drop(*ids)
    elif initialize:
        raise RuntimeError(
            "自动授权需要由 root 启动镜像入口，或将 ZMUSIC_AUTO_PERMISSIONS 设为 0"
        )
    _verify()
    if initialize:
        backup = os.environ.get("ZMUSIC_BACKUP_ROOT") or os.environ.get(
            "ZMUSIC_COPY_ROOT"
        )
        if backup and not os.access(backup, os.W_OK | os.X_OK):
            print(
                "[权限初始化] 备份根目录不可写或不可进入，请核实挂载和授权", flush=True
            )
        print(f"[权限初始化] 已降权 UID={os.getuid()} GID={os.getgid()}", flush=True)
    os.execvp(args[0], args)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, RuntimeError, ValueError, KeyError, IndexError) as error:
        sys.exit(f"容器启动失败 · {error}")
