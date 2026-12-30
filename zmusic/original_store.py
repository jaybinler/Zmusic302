"""NAS 单曲首份备份与切换。仅在独立工作目录中处理标签。"""

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from . import copy_tags
from .copy_check import ensure_space
from .drive_check import require

SCHEMA = """
CREATE TABLE IF NOT EXISTS originals(
 key TEXT PRIMARY KEY, relative TEXT UNIQUE NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS operations(
 id INTEGER PRIMARY KEY, key TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL,
 evidence TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP
);
PRAGMA user_version=1;
"""


def registry(path):
    """按分区和上游曲目标识读取登记，预检不会创建数据库。"""
    require(not path.is_symlink(), "登记库路径异常")
    if not path.exists():
        return {}
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
    ) as db:
        return {
            k: json.loads(v) for k, v in db.execute("SELECT key,state FROM originals")
        }


def _hash(path):
    if not os.path.lexists(path):
        return None
    require(
        path.resolve(strict=True) == path
        and path.is_file()
        and path.stat().st_nlink == 1,
        "文件链接或类型异常",
    )
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha1").hexdigest()


def pair(path):
    """完整读取歌曲与同名歌词，区分缺失与空文件。"""
    side = path.with_suffix(".lrc")
    require(
        not any(
            p.name.casefold() in (side.name.casefold(), path.name.casefold())
            and p.name not in (side.name, path.name)
            for p in path.parent.iterdir()
        ),
        "音频或歌词大小写冲突",
    )
    return {"audio": _hash(path), "lrc": _hash(side)}


def _paths(path):
    return {"audio": path, "lrc": path.with_suffix(".lrc")}


def check(source, backup, record, required, *, action, values):
    """只读检查真实路径、首份备份、写权限与临时空间。"""
    current = pair(source)
    require(current["audio"], "NAS 原件缺失")
    # 与 _stage 的 UTF-8 编码和切换时的摘要判断一致。备份只需读取原歌词。
    target_lrc = current["lrc"]
    if action == "restore":
        target_lrc = record["first"]["lrc"]
    elif "lyrics" in values:
        target_lrc = hashlib.sha1(
            values["lyrics"].encode(), usedforsecurity=False
        ).hexdigest()
    if current["lrc"] and current["lrc"] != target_lrc:
        require(
            os.access(source.with_suffix(".lrc"), os.W_OK),
            "本次需要替换或移除同名 LRC，但 NAS 歌词不可写",
        )
    require(backup.resolve() == backup, "备份路径包含链接")
    parent = backup.parent
    while not parent.exists():
        parent = parent.parent
    require(
        parent.is_dir()
        and os.access(source.parent, os.W_OK | os.X_OK)
        and os.access(source, os.W_OK),
        "NAS 原件或目录不可写",
    )
    size = sum(p.stat().st_size for p in _paths(source).values() if p.exists())
    extra = 0
    if record:
        require(current == record["current"], "NAS 内容在整理后发生变化，请复核")
        require(pair(backup) == record["first"], "首次备份缺失或摘要异常")
        size = max(
            size, sum(p.stat().st_size for p in _paths(backup).values() if p.exists())
        )
    else:
        require(os.access(parent, os.W_OK | os.X_OK), "备份目录不可写")
        require(
            not any(os.path.lexists(p) for p in _paths(backup).values()),
            "备份路径已占用且未登记",
        )
        if backup.parent.exists():
            pair(backup)
        ensure_space(parent, size)
        if source.stat().st_dev == parent.stat().st_dev:
            extra = size
    if required is not None:
        ensure_space(source.parent, 2 * size + required + extra)
    return current


def _copy(src, dst, expected):
    with src.open("rb") as reader, dst.open("xb") as writer:
        shutil.copyfileobj(reader, writer, 1024**2)
        writer.flush()
        os.fsync(writer.fileno())
    require(_hash(dst) == expected, "文件复制回读不一致")


def _publish(src, dst):
    # Windows rename 遇已有目标会失败。POSIX 使用同卷排他硬链接。
    if os.name == "nt":
        src.rename(dst)
    else:
        os.link(src, dst)
        src.unlink()


def _backup(source, backup, current):
    backup.parent.mkdir(parents=True, exist_ok=True)
    require(backup.parent.resolve() == backup.parent, "备份路径变化")
    with tempfile.TemporaryDirectory(dir=backup.parent, prefix=".first-") as temp:
        for key, p in _paths(source).items():
            if current[key]:
                tmp = Path(temp) / p.name
                _copy(p, tmp, current[key])
                _publish(tmp, _paths(backup)[key])
    require(pair(backup) == current, "首次备份回读异常")


def _stage(folder, source, backup, plan, values):
    old = folder / "old"
    new = folder / "new"
    old.mkdir()
    new.mkdir()
    restore = plan["action"] == "restore"
    for key, p in _paths(source).items():
        if plan["current"][key]:
            _copy(p, old / p.name, plan["current"][key])
        if restore:
            if plan["first"][key]:
                _copy(_paths(backup)[key], new / p.name, plan["first"][key])
        elif key == "lrc" and "lyrics" in values:
            data = values["lyrics"].encode()
            (new / p.name).write_bytes(data)
            require((new / p.name).read_bytes() == data, "独立歌词回读失败")
        elif plan["current"][key]:
            _copy(old / p.name, new / p.name, plan["current"][key])
    if not restore:
        copy_tags.write_copy(new / source.name, values)
    result = pair(new / source.name)
    if restore:
        require(result == plan["first"], "恢复副本与首份备份不一致")
    for p in _paths(source).values():
        staged = new / p.name
        if staged.exists():
            with staged.open("r+b") as stream:
                os.fsync(stream.fileno())
            shutil.copymode(p if p.exists() else source, staged)
        if (old / p.name).exists():
            shutil.copymode(p, old / p.name)
    return result


def _replace(src, dst, prior, expected):
    require(_hash(src) == expected, "待切换文件缺失或内容变化")
    require(_hash(dst) == prior, "切换时原件发生变化")
    if expected is None:
        require(dst.suffix == ".lrc" and prior, "仅允许恢复时移除本次新增的歌词")
        dst.unlink()
    elif prior is None:
        _publish(src, dst)
    else:
        os.replace(src, dst)


def _save(db, key, state):
    db.execute(
        "INSERT INTO originals VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET state=excluded.state, relative=excluded.relative",
        (key, state["relative"], json.dumps(state)),
    )


def execute(path, key, source, backup, plan, values, recheck):
    """持久登记首份原件；切换中失败时逆序恢复，冲突时保留工作区。"""
    require(not path.is_symlink(), "登记库路径异常")
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        recheck()
        state = plan["record"]
        if not state:
            _backup(source, backup, plan["current"])
            state = {
                k: plan[k]
                for k in (
                    "scope",
                    "backup",
                    "relative",
                    "first",
                    "current",
                    "cloud",
                    "identity",
                    "prefix",
                )
            }
            _save(db, key, state)
        event = db.execute(
            "INSERT INTO operations(key,action,status,evidence) VALUES(?,?,?,?)",
            (key, plan["action"], "prepared", json.dumps(plan)),
        ).lastrowid
        db.commit()
        folder = Path(tempfile.mkdtemp(dir=source.parent, prefix=".z302-"))
        changed = []
        clean = True
        response = {}
        try:
            result = _stage(folder, source, backup, plan, values)
            db.execute("BEGIN IMMEDIATE")
            recheck(state)
            require(
                pair(backup) == plan["first"] and pair(source) == plan["current"],
                "切换前内容变化",
            )
            for kind, p in _paths(source).items():
                if result[kind] != plan["current"][kind]:
                    _replace(
                        folder / "new" / p.name, p, plan["current"][kind], result[kind]
                    )
                    changed.append((kind, p))
            require(pair(source) == result, "切换后摘要不一致")
            status = "已恢复首次原件" if plan["action"] == "restore" else "NAS 已写入"
            pending = any(
                result[k] != (plan["cloud"][k] or {}).get("sha") for k in result
            )
            status += " · 115 待同步" if pending else " · 双端一致"
            _save(
                db,
                key,
                {
                    **state,
                    "relative": plan["relative"],
                    "prefix": plan["prefix"],
                    "identity": plan["identity"],
                    "current": result,
                    "status": status,
                },
            )
            db.execute(
                "UPDATE operations SET status=?,evidence=? WHERE id=?",
                (status, json.dumps({**plan, "result": result}), event),
            )
            db.commit()
            response.update(message=status, backup=plan["backup"])
            return response
        except Exception:
            clean = False
            db.rollback()
            try:
                for kind, p in reversed(changed):
                    _replace(
                        folder / "old" / p.name, p, result[kind], plan["current"][kind]
                    )
                    require(_hash(p) == plan["current"][kind], "回滚校验失败")
            except Exception:  # noqa: BLE001 - 回滚异常必须保留现场
                clean = False
                db.execute(
                    "UPDATE operations SET status='人工恢复' WHERE id=?", (event,)
                )
                db.commit()
                require(False, "回滚遇到冲突，保留现场 " + folder.name)
            clean = True
            db.execute(
                "UPDATE operations SET status=? WHERE id=?",
                ("已回滚" if changed else "未切换", event),
            )
            db.commit()
            raise
        finally:
            if clean:
                try:
                    shutil.rmtree(folder)
                except OSError:
                    if response:
                        response["message"] += " · 临时目录待清理 " + folder.name
                    else:
                        require(False, "操作未完成，临时目录待复核 " + folder.name)
