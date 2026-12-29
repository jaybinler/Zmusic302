"""D07 管理端。路径只来自部署配置与只读扫描，副本始终位于独立目录。"""

import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import tempfile
import threading
from contextlib import closing
from pathlib import Path
from typing import Literal

from mutagen import MutagenError
from pydantic import Field

from . import copy_tags, overlay_store, write_plan
from .settings import Failure, Model
from .storage import digest

PAGE = 20
MEDIA_ERRORS = (
    OSError,
    ValueError,
    MutagenError,
    EOFError,
    TypeError,
    LookupError,
    OverflowError,
)


class Request(Model):
    """只接受资料库分区、游标和已有预览标识，不接受客户端路径或标签。"""

    action: Literal["scan", "page", "copy"]
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    session: str = Field(default="", max_length=48)
    after: int = Field(default=0, ge=0, le=2**63 - 1)
    track: int = Field(default=0, ge=0, le=2**63 - 1)
    token: str = Field(default="", max_length=64)


def _root(name):
    setting = os.getenv(name)
    if not setting:
        return None
    path = Path(setting)
    if (
        not path.is_absolute()
        or path == path.parent
        or not path.is_dir()
        or path.resolve(strict=True) != path
    ):
        raise Failure(409, "请检查整理目录挂载，必须是独立绝对目录")
    return path


def _index(root):
    found = {}
    if not root:
        return found
    prefix = os.getenv("ZMUSIC_SOURCE_PREFIX", "").rstrip("/")
    if not prefix and os.getenv("ZMUSIC_SOURCE_PREFIX") == "/":
        prefix = "/"

    def fail(exc):
        raise exc

    for folder, dirs, files in os.walk(root, onerror=fail):
        dirs[:] = [d for d in dirs if not (Path(folder) / d).is_symlink()]
        for name in files:
            path = Path(folder) / name
            if (
                path.suffix.lower() not in copy_tags.FORMATS
                or path.is_symlink()
                or not path.is_file()
            ):
                continue
            rel = path.relative_to(root).as_posix()
            remote = (prefix.rstrip("/") + "/" if prefix else "") + rel
            stamp = _stamp(path, root)
            found[digest(remote, str(stamp[2]))] = path, stamp
    return found


def _snapshot(path, scope, after, tid):
    if path.is_symlink() or not path.is_file():
        raise Failure(409, "invalid_library")
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as db:
        db.row_factory = sqlite3.Row
        return _collect(db, scope, after, tid)


def _collect(db, scope, after, tid):
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    items = db.execute(
        """
      SELECT id,sid,identity,review,summary FROM tracks WHERE scope=? AND
      ((?=0 AND id>?) OR id=?) ORDER BY id LIMIT ?""",
        (scope, tid, after, tid, PAGE + 1),
    ).fetchall()
    selected = items[:PAGE]
    tracks = overlay_store.tracks(
        db, scope, [r["sid"] for r in selected], for_copy=True
    )
    duplicates = {
        r[0]
        for r in db.execute(
            """
        SELECT identity FROM tracks WHERE scope=? AND identity IN (SELECT value FROM json_each(?))
        GROUP BY identity HAVING count(*)>1""",
            (scope, json.dumps([r["identity"] for r in selected])),
        )
    }
    result = []
    for row in selected:
        info = dict(row)
        t = tracks.get(row["sid"])
        if not t or t.identity in duplicates:
            info["review"] = 1
        else:
            values = {
                k: overlay_store.resource(db, t, k)
                if k in ("coverArt", "lyrics")
                else t.values[k]
                for k, rank in t.priority.items()
                if rank >= 3
            }
            obs = {
                r[0]: json.loads(r[1])
                for r in db.execute(
                    "SELECT source,value FROM observations WHERE track=? AND verified=1 AND source IN ('原曲','getSong')",
                    (t.tid,),
                )
            }
            info.update(
                values=values,
                locked=[k for k, v in t.priority.items() if v == 4],
                raw=obs.get("原曲", {}),
                detail=obs.get("getSong", {}),
            )
        result.append(info)
    return result, len(items) > PAGE


def _stamp(path, root):
    if (
        path.resolve(strict=True) != path
        or not path.is_relative_to(root)
        or not path.is_file()
    ):
        raise ValueError
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _preview(info, index, root, session):
    row = {
        "id": info["id"],
        "title": json.loads(info["summary"] or "{}").get("title") or "未命名",
        "status": "身份待核实",
        "changes": [],
        "bytes": 0,
    }
    if info["review"]:
        return row, {}
    path, stamp = index.get(info["identity"], (None, None))
    if path:
        if stamp != _stamp(path, root):
            raise Failure(409, "selection_changed")
        old, multiple = copy_tags.read(path)
        if stamp != _stamp(path, root):
            raise ValueError
        relative = path.relative_to(root)
        row.update(
            path=relative.as_posix(), names=write_plan.names(relative), size=stamp[2]
        )
    else:
        old, multiple = info["raw"], set()
        if old.get("coverArt"):
            old = {**old, "coverArt": "已有，未比对"}
    changes, values = write_plan.plan(
        old, multiple, info["values"], info["locked"], info["detail"]
    )
    row.update(changes=changes, status="仅名称建议" if row.get("names") else "无变化")
    if not path:
        row["status"] = "仅资料库快照" if old else "缺少原曲快照"
    elif any(c["review"] for c in changes):
        row["status"] = "待复核"
    elif values:
        row.update(
            status="可生成副本",
            bytes=stamp[2]
            + sum(len(v.encode()) for v in values.values()) * 2
            + 1024**2,
            token=digest(session, info, stamp, values),
        )
    return row, values


def _stage(source, out, values, required, recheck):
    if shutil.disk_usage(out).free < required:
        raise Failure(409, "副本目录空间不足")
    with tempfile.TemporaryDirectory(dir=out, prefix=".work-") as temp:
        folder = Path(temp)
        target = folder / source.name
        with source.open("rb") as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst, 1024**2)
        with source.open("rb") as src, target.open("rb") as dst:
            if (
                hashlib.file_digest(src, "sha256").digest()
                != hashlib.file_digest(dst, "sha256").digest()
            ):
                raise ValueError
        copy_tags.write_copy(target, values)
        if "lyrics" in values:
            data = values["lyrics"].encode()
            side = target.with_suffix(".lrc")
            side.write_bytes(data)
            if side.read_bytes() != data:
                raise ValueError
        recheck()
        # 移出临时目录前先建立独占结果目录，避免替换现有文件。
        final = Path(tempfile.mkdtemp(dir=out, prefix="verified-"))
        try:
            folder.rename(final / "music")
        except Exception:
            final.rmdir()
            raise
        return {"folder": final.name + "/music", "verified": True}


class Service:
    """每个管理进程只保留最近一次只读路径索引，串行限制文件 I/O。"""

    def __init__(self, library):
        self.library = library
        self.guard = threading.Lock()
        self.index = {}
        self.completed = {}
        self.session = ""
        self.scope = ""

    def execute(self, cmd):
        """在工作线程生成预览或按预览版本创建单曲副本。"""
        if not self.guard.acquire(False):
            raise Failure(409, "busy")
        try:
            if self.library.restoring:
                raise Failure(409, "busy")
            root = _root("ZMUSIC_SOURCE_ROOT")
            out = _root("ZMUSIC_COPY_ROOT")
            if (
                root
                and out
                and (
                    root.is_relative_to(out)
                    or out.is_relative_to(root)
                    or root.samefile(out)
                )
            ):
                raise Failure(409, "原曲与副本目录必须分开")
            if cmd.action == "scan":
                self.index = _index(root)
                self.completed.clear()
                self.scope = cmd.scope
                self.session = secrets.token_hex(24)
            elif not self.session or (cmd.session, cmd.scope) != (
                self.session,
                self.scope,
            ):
                raise Failure(409, "预览已失效，请重新扫描")
            db = self.library.catalog.path
            if cmd.action == "copy":
                if not root or not out or not cmd.track or not cmd.token:
                    raise Failure(409, "需要有效预览及独立副本目录")

                def load():
                    items, _ = _snapshot(db, cmd.scope, 0, cmd.track)
                    if not items or self.library.restoring:
                        raise Failure(409, "selection_changed")
                    row, values = _preview(items[0], self.index, root, self.session)
                    if row.get("token") != cmd.token:
                        raise Failure(409, "selection_changed")
                    return row, values

                row, values = load()
                if cmd.token not in self.completed:
                    self.completed[cmd.token] = _stage(
                        root / row["path"], out, values, row["bytes"], load
                    )
                return self.completed[cmd.token]
            items, more = _snapshot(db, cmd.scope, cmd.after, 0)
            rows = []
            for info in items:
                try:
                    rows.append(_preview(info, self.index, root, self.session)[0])
                except (*MEDIA_ERRORS, Failure):
                    rows.append(
                        {
                            "id": info["id"],
                            "title": "无法读取",
                            "status": "文件异常，请复核",
                            "changes": [],
                            "bytes": 0,
                        }
                    )
            return {
                "rows": rows,
                "session": self.session,
                "more": more,
                "indexed": len(self.index),
                "enabled": bool(root and out),
            }
        except Failure:
            raise
        except (*MEDIA_ERRORS, sqlite3.Error):
            raise Failure(409, "文件操作失败，请检查挂载权限、格式及校验结果") from None
        finally:
            self.guard.release()
