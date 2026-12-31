"""NAS 单曲首份备份与切换。仅在独立工作目录中处理标签。"""

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path

from . import copy_tags
from .copy_check import ensure_space
from .drive_check import require
from .settings import Failure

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


@contextmanager
def _phase(name):
    """只公开步骤、文件名和错误码，不返回系统路径或上游响应。"""
    try:
        yield
    except Failure as exc:
        raise Failure(exc.status, f"{name} · {exc.code}") from None
    except OSError as exc:
        reason = (
            "目标已存在，禁止覆盖"
            if isinstance(exc, FileExistsError)
            else type(exc).__name__
        )
        raise Failure(409, f"{name} · {reason} (Errno {exc.errno})") from None
    except sqlite3.Error:
        raise Failure(409, f"{name} · 登记库操作失败，请检查 /data") from None


def _hash(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    with _phase(path.name):
        require(
            not stat.S_ISLNK(info.st_mode) and path.resolve(strict=True) == path,
            "路径包含链接",
        )
        require(stat.S_ISREG(info.st_mode), "不是普通文件")
        require(
            info.st_nlink == 1,
            f"硬链接数 {info.st_nlink}，预期 1，请核对其他链接及回收站",
        )
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            require(
                os.path.samestat(info, opened) and opened.st_nlink == 1,
                "打开时文件身份或链接数变化",
            )
            result = hashlib.file_digest(stream, "sha1").hexdigest()
            end = path.lstat()
            require(
                os.path.samestat(opened, end)
                and end.st_nlink == 1
                and (opened.st_size, opened.st_mtime_ns)
                == (end.st_size, end.st_mtime_ns),
                "读取时文件发生变化",
            )
            return result


def pair(path):
    """完整读取歌曲与同名歌词，区分缺失与空文件。"""
    side = sidecar(path)
    return {"audio": _hash(path), "lrc": _hash(side)}


def sidecar(path):
    """解析本地真实歌词名，拒绝重复音频、重复歌词或目录占用。"""
    side = path.with_suffix(".lrc")
    if not path.parent.exists():
        return side
    matches = []
    for candidate in path.parent.iterdir():
        if candidate.name.casefold() == path.name.casefold():
            require(candidate.name == path.name, "NAS 同名音频或大小写冲突")
        if candidate.name.casefold() == side.name.casefold():
            require(
                not candidate.is_symlink() and candidate.is_file(), "独立歌词类型冲突"
            )
            matches.append(candidate)
    require(len(matches) <= 1, "NAS 独立歌词重名，需人工复核")
    return matches[0] if matches else side


def _paths(path):
    return {"audio": path, "lrc": sidecar(path)}


def check(source, backup, record, required, *, action, values):
    """只读检查真实路径、首份备份、写权限与临时空间。"""
    with _phase("NAS 原件预检"):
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
            os.access(sidecar(source), os.W_OK),
            "本次需要替换或移除同名 LRC，但 NAS 歌词不可写",
        )
    require(backup.resolve() == backup, "备份路径包含链接")
    parent = backup.parent
    while not parent.exists():
        parent = parent.parent
    require(parent.is_dir(), f"备份上级路径不是目录 · {parent.name}")
    require(
        os.access(source.parent, os.W_OK | os.X_OK),
        f"NAS 专辑目录不可写或不可进入 · {source.parent.name}",
    )
    require(os.access(source, os.W_OK), f"NAS 音频不可写 · {source.name}")
    size = sum(p.stat().st_size for p in _paths(source).values() if p.exists())
    extra = 0
    if record:
        require(current == record["current"], "NAS 内容在整理后发生变化，请复核")
    if record and not record.get("nasCleared"):
        with _phase("核验已登记备份"):
            require(pair(backup) == record["first"], "首次备份缺失或摘要异常")
        size = max(
            size, sum(p.stat().st_size for p in _paths(backup).values() if p.exists())
        )
    else:
        require(os.access(parent, os.W_OK | os.X_OK), "备份目录不可写")
        for p in _paths(backup).values():
            require(
                not os.path.lexists(p),
                f"备份路径已占用且未登记 · {p.name}，请人工核对，禁止覆盖",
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


def _backup(source, backup, current):
    # 直接排他创建，避免回收站长期保留临时硬链接。任一失败均不清理已落盘的首份文件。
    with _phase("创建备份目录"):
        backup.parent.mkdir(parents=True, exist_ok=True)
        require(backup.parent.resolve() == backup.parent, "备份路径变化")
    for key, p in _paths(source).items():
        if current[key]:
            with _phase("首次备份 · " + p.name):
                _copy(p, _paths(backup)[key], current[key])
    with _phase("首次备份回读"):
        require(pair(backup) == current, "备份与原件摘要不符")
        require(pair(source) == current, "备份期间原件发生变化")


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


def _add_lyrics(src, dst, expected):
    # 仅在确认仍是本次创建的同一文件且内容为预期前缀时补偿失败的新增。
    created = None
    try:
        with src.open("rb") as reader, dst.open("xb") as writer:
            created = os.fstat(writer.fileno())
            shutil.copyfileobj(reader, writer, 1024**2)
            writer.flush()
            os.fsync(writer.fileno())
        require(_hash(dst) == expected, "新增歌词回读不一致")
    except Exception:
        if created is not None:
            info = dst.lstat()
            require(
                os.path.samestat(created, info)
                and info.st_nlink == 1
                and info.st_size <= src.stat().st_size
                and _hash(src) == expected,
                "新增歌词身份变化，保留现场",
            )
            with src.open("rb") as reader, dst.open("rb") as actual:
                while chunk := actual.read(1024**2):
                    require(
                        reader.read(len(chunk)) == chunk, "新增歌词内容变化，保留现场"
                    )
            end = dst.lstat()
            require(
                os.path.samestat(info, end)
                and end.st_nlink == 1
                and (end.st_size, end.st_mtime_ns) == (info.st_size, info.st_mtime_ns),
                "新增歌词状态变化，保留现场",
            )
            dst.unlink()
        raise


def _replace(src, dst, prior, expected):
    require(_hash(src) == expected, "待切换文件缺失或内容变化")
    require(_hash(dst) == prior, "切换时原件发生变化")
    if expected is None:
        require(dst.suffix.lower() == ".lrc" and prior, "仅允许恢复时移除本次新增的歌词")
        dst.unlink()
    elif prior is None:
        require(dst.suffix.lower() == ".lrc", "禁止创建缺失的正式音频")
        with _phase("排他创建 LRC，失败时请复核同名文件"):
            _add_lyrics(src, dst, expected)
    else:
        os.replace(src, dst)


def _save(db, key, state):
    db.execute(
        "INSERT INTO originals VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET state=excluded.state, relative=excluded.relative",
        (key, state["relative"], json.dumps(state)),
    )


def _prepare_event(db, key, source, backup, plan, recheck):
    # 在文件系统发生变化前提交操作意图。进程退出后即使没有登记，也能看到中断的任务。
    state = plan["record"]
    with _phase("记录单曲任务"), db:
        event = db.execute(
            "INSERT INTO operations(key,action,status,evidence) VALUES(?,?,?,?)",
            (
                key,
                plan["action"],
                "复核中" if state else "首次备份中",
                json.dumps(plan),
            ),
        ).lastrowid
    try:
        with _phase("切换前准备"), db:
            db.execute("BEGIN IMMEDIATE")
            recheck()
            if state and state.get("nasCleared"):
                _backup(source, backup, plan["current"])
                state = {
                    **state,
                    "first": plan["current"],
                    "nasCleared": False,
                    "resetFirst": True,
                    "activeTask": plan.get("task"),
                }
                _save(db, key, state)
            elif not state:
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
                if plan.get("task"):
                    state["activeTask"] = plan["task"]
                with _phase("登记首次备份"):
                    _save(db, key, state)
            db.execute("UPDATE operations SET status='prepared' WHERE id=?", (event,))
    except Exception as exc:
        with db:
            db.execute(
                "UPDATE operations SET status=? WHERE id=?",
                ("复核失败" if plan["record"] else "首次备份未完成", event),
            )
        if isinstance(exc, Failure) and not plan["record"]:
            raise Failure(
                exc.status, f"{exc.code} · 首次备份未登记，原件未切换，请核对备份目录"
            ) from None
        raise
    return event, state


def execute(path, key, source, backup, plan, values, recheck):
    """持久登记首份原件；切换中失败时逆序恢复，冲突时保留工作区。"""
    require(not path.is_symlink(), "登记库路径异常")
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.executescript(SCHEMA)
        event, state = _prepare_event(db, key, source, backup, plan, recheck)
        folder = None
        changed = []
        clean = True
        response = {}
        try:
            with _phase("创建 NAS 工作目录"):
                folder = Path(tempfile.mkdtemp(dir=source.parent, prefix=".z302-"))
            with _phase("处理工作副本 · " + source.name):
                result = _stage(folder, source, backup, plan, values)
            db.execute("BEGIN IMMEDIATE")
            with _phase("切换前复核"):
                recheck(state)
            require(
                pair(backup) == plan["first"] and pair(source) == plan["current"],
                "切换前内容变化",
            )
            for kind, p in _paths(source).items():
                if result[kind] != plan["current"][kind]:
                    with _phase("正式切换 · " + p.name):
                        _replace(
                            folder / "new" / p.name,
                            p,
                            plan["current"][kind],
                            result[kind],
                        )
                    changed.append((kind, p))
            with _phase("切换后回读"):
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
                    "lastTask": plan.get("task"),
                    "skippedYear": plan.get("skippedYear", False),
                    "activeTask": plan.get("task"),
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
        except Exception as exc:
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
            if isinstance(exc, Failure):
                outcome = "已回滚已切换文件" if changed else "未切换原件"
                raise Failure(
                    exc.status, f"{exc.code} · {outcome}，首份备份已登记"
                ) from None
            raise
        finally:
            if clean and folder is not None:
                try:
                    shutil.rmtree(folder)
                except OSError:
                    if response:
                        response["message"] += " · 临时目录待清理 " + folder.name
                    else:
                        require(False, "操作未完成，临时目录待复核 " + folder.name)
