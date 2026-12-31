"""D07 管理端。路径只来自部署配置与只读扫描，正式写入由独立流程复核。"""

import asyncio
import json
import os
import secrets
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Literal

import httpx
from pydantic import Field

from . import copy_tags, id3_dates, overlay_store, source_match, write_plan
from .copy_check import MEDIA_ERRORS, step
from .settings import Failure, Model, sync_enabled
from .storage import digest

PAGE = 20


class Diagnose(Model):
    """单曲按需复核，仅引用已保存账号的版本和当前分区中的曲目。"""

    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    session: str = Field(pattern=r"^[a-f0-9]{48}$")
    track: int = Field(ge=1, le=2**63 - 1)
    saved: str = Field(pattern=r"^[a-f0-9]{64}$")


class Request(Model):
    """只接受资料库分区、游标和已有预览标识，不接受客户端路径或标签。"""

    action: Literal["scan", "page"]
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    session: str = Field(default="", max_length=48)
    after: int = Field(default=0, ge=0, le=2**63 - 1)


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


def _mounts(root):
    # 仅报告挂载层面的能力，逐曲 ACL 和备份内容仍由正式预检核验。
    data = {"writable": False, "backupReady": False, "writeMounted": False}
    try:
        writable = _root("ZMUSIC_WRITE_ROOT")
        if not root or not writable or not writable.samefile(root):
            return data
        if hasattr(os, "statvfs") and os.statvfs(writable).f_flag & getattr(
            os, "ST_RDONLY", 1
        ):
            return data
        data["writeMounted"] = True
        backup = _root("ZMUSIC_BACKUP_ROOT") or _root("ZMUSIC_COPY_ROOT")
        if backup and all(
            not (
                base.samefile(backup)
                or base.is_relative_to(backup)
                or backup.is_relative_to(base)
            )
            for base in (root, writable)
        ):
            data["writable"] = True
            data["backupReady"] = os.access(backup, os.W_OK | os.X_OK)
    except (Failure, OSError, RuntimeError):
        pass
    return data


def _snapshot(path, scope, after, tid, index):
    if path.is_symlink() or not path.is_file():
        raise Failure(409, "invalid_library")
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as db:
        db.row_factory = sqlite3.Row
        if not after and not tid and not getattr(index, "bound", False):
            index.bind(db, scope)
            index.bound = True
        return _collect(db, scope, after, tid, index)


def _collect(db, scope, after, tid, index):
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    items = db.execute(
        """
      SELECT id,sid,identity,review,summary,d.folder FROM tracks LEFT JOIN track_dirs d ON d.track=tracks.id WHERE scope=? AND
      ((?=0 AND id>?) OR id=?) ORDER BY id LIMIT ?""",
        (scope, tid, after, tid, PAGE + 1),
    ).fetchall()
    selected = items[:PAGE]
    tracks = overlay_store.tracks(
        db, scope, [r["sid"] for r in selected], for_copy=True
    )
    keys = {k for row in selected for k in index.related(row["identity"])}
    counts = dict(
        db.execute(
            """
        SELECT identity,count(*) FROM tracks WHERE scope=? AND identity IN (SELECT value FROM json_each(?))
        GROUP BY identity""",
            (scope, json.dumps(list(keys))),
        )
    )
    result = []
    for row in selected:
        info = dict(row)
        t = tracks.get(row["sid"])
        key = row["identity"]
        if not key:
            info["reason"] = "资料库缺少文件身份"
        elif not t:
            info["reason"] = "曲目身份已变化，需复核"
        elif len(index.matches.get(key, ())) > 1:
            info["reason"] = "同一身份命中多个本地文件"
        elif sum(counts.get(k, 0) for k in index.related(key)) > 1:
            info["reason"] = "多条曲目共用同一文件身份"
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


def _preview(info, index, root, session):
    row = {
        "artist": info.get("values", {}).get("artist")
        or json.loads(info["summary"] or "{}").get("artist", ""),
        "album": info.get("values", {}).get("album")
        or json.loads(info["summary"] or "{}").get("album", ""),
        "id": info["id"],
        "title": json.loads(info["summary"] or "{}").get("title") or "未命名",
        "status": "身份待核实",
        "changes": [],
        "bytes": 0,
    }
    if "reason" in info:
        row["reason"] = info["reason"]
        return row, {}
    hit = index.matches.get(info["identity"])
    path = None
    if hit:
        file = hit[0]
        path, stamp = file.path, file.stamp
        row["origin"] = file.origins[info["identity"]]
        try:
            if stamp != source_match.stamp(path, root):
                raise Failure(409, "selection_changed")
            old, multiple = copy_tags.read(path)
            if stamp != source_match.stamp(path, root):
                raise Failure(409, "selection_changed")
        except Failure:
            row.update(status="文件已变化", reason="扫描后文件发生变化，请重新扫描")
            return row, {}
        except PermissionError:
            row.update(status="读取失败", reason="容器无权读取原曲，请检查只读挂载权限")
            return row, {}
        except FileNotFoundError:
            row.update(status="文件已变化", reason="文件已移除，请重新扫描")
            return row, {}
        except (*MEDIA_ERRORS, RuntimeError):
            row.update(status="文件异常，请复核", reason="无法读取文件或解析标签")
            return row, {}
        relative = path.relative_to(root)
        row.update(
            path=relative.as_posix(), names=write_plan.names(relative), size=stamp[2]
        )
    else:
        row["reason"] = index.miss(info["folder"])
        old, multiple = info["raw"], set()
        if old.get("coverArt"):
            old = {**old, "coverArt": "已有，未比对"}
    changes, values = write_plan.plan(
        old, multiple, info["values"], info["locked"], info["detail"]
    )
    if path and path.suffix.lower() == ".mp3" and "year" in values:
        try:
            dates = id3_dates.inspect(path)
            if not dates.can_replace():
                values.pop("year")
                for change in changes:
                    if change["field"] == "year":
                        change.update(
                            review=True, reason="保留原日期 · " + dates.describe()
                        )
        except (*MEDIA_ERRORS, Failure, RuntimeError):
            row.update(
                status="待复核", reason="无法安全核对原始 ID3 日期", changes=changes
            )
            return row, {}
    row.update(changes=changes, status="仅名称建议" if row.get("names") else "无变化")
    if not path:
        row["status"] = "仅资料库快照" if old else "缺少原曲快照"
    elif any(c["review"] for c in changes) and not values:
        row["status"] = "待复核"
    elif values:
        if any(c["field"] == "year" and c["review"] for c in changes):
            row["skippedYear"] = True
        row.update(
            status="待整理",
            bytes=stamp[2]
            + sum(len(v.encode()) for v in values.values()) * 2
            + 1024**2,
            token=digest(session, info, stamp, values),
        )
    return row, values


class Service:
    """每个管理进程只保留最近一次只读路径索引，串行限制文件 I/O。"""

    def __init__(self, library):
        self.library = library
        self.guard = threading.Lock()
        self.index = None
        self.selection = {}
        self.scan_done = False
        self.session = ""
        self.scope = ""
        self.pending = None

    def _rules(self):
        return source_match.prefixes(self.library.rt.cfg)

    async def diagnose(self, cmd):
        """仅在明确点击后请求一次极音乐 getSong，不连接 115、不修改预览结果。"""
        from .diagnostics import _params
        from .library import _scope
        from .metadata_overlay import authorized

        if not self.guard.acquire(False):
            raise Failure(409, "busy")
        try:
            await asyncio.to_thread(self._validate, cmd)
            rt = self.library.rt
            cfg = rt.cfg
            user, password = await asyncio.to_thread(
                rt.vault.read, cfg.server.upstream, cmd.saved
            )
            if _scope(cfg, user) != cmd.scope:
                raise Failure(409, "scope_mismatch")
            items, _ = await asyncio.to_thread(
                _snapshot,
                self.library.catalog.path,
                cmd.scope,
                0,
                cmd.track,
                self.index,
            )
            if not items:
                raise Failure(409, "selection_changed")
            item = items[0]
            async with httpx.AsyncClient(
                timeout=cfg.server.timeout_seconds, trust_env=False
            ) as client:
                song = await authorized(
                    client, cfg, _params(user, password), item["sid"]
                )
            await asyncio.to_thread(self._validate, cmd)
            return await asyncio.to_thread(self.index.explain, song, item["identity"])
        except (httpx.HTTPError, sqlite3.Error, *MEDIA_ERRORS):
            raise Failure(502, "无法核对极音乐曲目信息，请检查服务与账号") from None
        finally:
            self.guard.release()

    def _validate(self, cmd):
        if not self.session or (cmd.session, cmd.scope) != (self.session, self.scope):
            raise Failure(409, "预览已失效，请重新扫描")
        if (
            self.library.restoring
            or self._rules() != self.index.rules
            or self.index.root != _root("ZMUSIC_SOURCE_ROOT")
        ):
            raise Failure(409, "来源配置已变化，请重新扫描")

    def execute(self, cmd):
        """在工作线程只读扫描并绑定曲目身份和预览版本。"""
        if not self.guard.acquire(False):
            raise Failure(409, "busy")
        try:
            if self.library.restoring:
                raise Failure(409, "busy")
            with step("检查原曲挂载", shared=True, source=True):
                root = _root("ZMUSIC_SOURCE_ROOT")
            if cmd.action not in ("scan", "page"):
                raise Failure(400, "invalid_input")
            if cmd.action == "scan":
                self.index = source_match.Index(root, self._rules(), cmd.scope)
                from .originals import reconnect

                self.session = ""
                self.pending = None
                reconnect(self, cmd.scope)
                self.selection.clear()
                self.scan_done = False
                self.scope = cmd.scope
                self.session = secrets.token_hex(24)
            else:
                self._validate(cmd)
            db = self.library.catalog.path
            items, more = _snapshot(db, cmd.scope, cmd.after, 0, self.index)
            rows = []
            for info in items:
                try:
                    row = _preview(info, self.index, root, self.session)[0]
                    status = self.index.registered.get(digest(cmd.scope, info["sid"]))
                    if status:
                        row["originalStatus"] = status
                        row["cloudBackup"] = (
                            digest(cmd.scope, info["sid"]) in self.index.cloud_backups
                        )
                        if row["status"] == "无变化":
                            row["status"] = (
                                "已同步"
                                if "双端已同步" in status or "双端一致" in status
                                else "已整理"
                            )
                        row["nasCleared"] = (
                            digest(cmd.scope, info["sid"]) in self.index.cleared
                        )
                    self.selection[row["id"]] = (
                        info["sid"],
                        row.get("path"),
                        row.get("token"),
                        row["title"],
                        status,
                    )
                    rows.append(row)
                except (*MEDIA_ERRORS, Failure):
                    self.selection[info["id"]] = (
                        info["sid"],
                        None,
                        None,
                        "无法读取",
                        None,
                    )
                    rows.append(
                        {
                            "id": info["id"],
                            "title": "无法读取",
                            "reason": "资料异常，无法生成预览",
                            "status": "文件异常，请复核",
                            "changes": [],
                            "bytes": 0,
                        }
                    )
            self.scan_done = not more
            return {
                "rows": rows,
                "session": self.session,
                "more": more,
                "indexed": len(self.index.files),
                "skipped": self.index.skipped,
                "sources": [
                    {"name": label, "prefix": prefix}
                    for prefix, label in self.index.rules
                    if prefix not in ("", "/")
                ],
                "mounted": bool(root),
                **_mounts(root),
                "cloudSync": sync_enabled(self.library.rt.cfg),
            }
        except Failure:
            raise
        except sqlite3.Error:
            raise Failure(409, "读取资料库失败，请检查数据库状态后重试") from None
        except MEDIA_ERRORS as exc:
            raise Failure(
                409, f"整理任务失败 · {type(exc).__name__}，请重新扫描"
            ) from None
        finally:
            self.guard.release()
