"""管理员单曲 NAS 诊断。只使用已校验的索引路径，不访问云端或改动权限。"""

import os
import re
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

from .drive_check import require
from .original_store import sidecar


def _mount(path):
    try:
        lines = Path("/proc/self/mountinfo").read_text(errors="replace").splitlines()
    except OSError:
        return "未知"
    matches = []
    for line in lines:
        fields, sep, tail = line.partition(" - ")
        left = fields.split()
        if not sep or len(left) < 6 or not tail.split():
            continue
        root = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left[4]))
        if path.is_relative_to(root):
            matches.append((len(root.parts), tail.split()[0]))
    return max(matches, default=(0, "未知"))[1]


def _describe(label, path, directory=False):
    data = {"label": label, "name": path.name}
    try:
        info = path.lstat()
        if path.resolve(strict=True) != path:
            return {**data, "problem": "链接路径，禁止使用"}
        item_type = stat.S_ISDIR if directory else stat.S_ISREG
        if not item_type(info.st_mode):
            return {**data, "problem": "类型异常"}
        data.update(
            owner=f"{info.st_uid}:{info.st_gid}",
            mode=f"{stat.S_IMODE(info.st_mode):04o}",
            read=os.access(path, os.R_OK),
            write=os.access(path, os.W_OK),
            links=info.st_nlink,
        )
        if directory:
            data.update(
                search=os.access(path, os.X_OK),
                fs=_mount(path),
                free=shutil.disk_usage(path).free,
            )
            if hasattr(os, "statvfs") and hasattr(os, "ST_RDONLY"):
                data["readonly"] = bool(os.statvfs(path).f_flag & os.ST_RDONLY)
        elif info.st_nlink != 1:
            data["problem"] = (
                f"硬链接数 {info.st_nlink}，预期 1，请检查回收站与其他链接"
            )
    except FileNotFoundError:
        data["missing"] = True
    except (OSError, RuntimeError) as exc:
        data["problem"] = f"读取失败 · {type(exc).__name__}"
    return data


def _probe(label, parent):
    step = "创建临时目录"
    steps = []
    result = {"label": label, "ok": False, "steps": steps}
    try:
        with tempfile.TemporaryDirectory(prefix=".z302-probe-", dir=parent) as folder:
            steps.append(step)
            stage = Path(folder) / "stage"
            stage.mkdir()
            target = Path(folder) / "target.tmp"
            work = stage / "work.tmp"
            step = "排他创建及落盘"
            for p, content in ((target, b"old"), (work, b"new")):
                with p.open("xb") as f:
                    f.write(content)
                    f.flush()
                    os.fsync(f.fileno())
            steps.append(step)
            step = "同名防覆盖"
            try:
                with target.open("xb"):
                    raise OSError("exclusive")
            except FileExistsError:
                pass
            if target.read_bytes() != b"old" or target.stat().st_nlink != 1:
                raise OSError("verify")
            steps.append(step)
            step = "跨目录替换并回读"
            os.replace(work, target)
            if target.read_bytes() != b"new" or target.stat().st_nlink != 1:
                raise OSError("replace")
            steps.append(step)
            step = "删除临时文件与目录"
            target.unlink()
        steps.append(step)
        result["ok"] = True
    except OSError as exc:
        result["error"] = f"{step}失败 · {type(exc).__name__}" + (
            f" (Errno {exc.errno})" if exc.errno else ""
        )
    return result


def report(path, key, source, backup, record, *, probe):
    """返回进程权限和上次任务状态。显式测试仅在私有临时目录操作。"""
    require(backup.parent.resolve() == backup.parent, "备份上级目录包含链接，停止诊断")
    parent = backup.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    rows = [
        _describe("专辑目录", source.parent, True),
        _describe("音频", source),
        _describe("独立歌词", sidecar(source)),
        _describe(
            "备份目录" if parent == backup.parent else "备份上级目录", parent, True
        ),
        _describe("备份音频", backup),
        _describe("备份歌词", sidecar(backup)),
    ]
    occupied = any(not r.get("missing") for r in rows[4:])
    state = (
        "已登记"
        if record
        else (
            "路径已占用或不可核实，未登记，禁止覆盖" if occupied else "未登记，路径空闲"
        )
    )
    latest = None
    if path.exists():
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as db:
            last = db.execute(
                "SELECT status FROM operations WHERE key=? ORDER BY id DESC LIMIT 1",
                (key,),
            ).fetchone()
            if last:
                latest = last[0]
    checks = []
    if probe:
        for row, folder in ((rows[0], source.parent), (rows[3], parent)):
            require(
                not row.get("problem") and not row.get("missing"),
                "目录异常，不能执行临时测试",
            )
            checks.append(_probe(row["label"], folder))
    return {
        "uid": getattr(os, "geteuid", lambda: None)(),
        "gid": getattr(os, "getegid", lambda: None)(),
        "rows": rows,
        "backup": state,
        "latest": latest,
        "checks": checks,
    }
