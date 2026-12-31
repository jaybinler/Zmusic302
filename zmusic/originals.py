"""单曲管理命令绑定扫描、资料版本、文件证据及管理员会话。"""

import asyncio
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
from pydantic import Field

from . import (
    drive_check,
    drive_sync,
    original_diagnostics,
    original_store,
    source_match,
    writeback,
)
from .copy_check import MEDIA_ERRORS
from .drive_check import require
from .settings import Failure, Model, parts, sync_enabled
from .storage import digest


class Command(Model):
    """仅接受已有扫描中的曲目和一次性确认票据。"""

    action: Literal[
        "write", "sync", "restore", "inspect", "probe", "clean", "restore115", "check"
    ]
    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    session: str = Field(pattern=r"^[a-f0-9]{48}$")
    track: int = Field(ge=1, le=2**63 - 1)
    token: str = Field(default="", max_length=64)
    ticket: str = Field(default="", max_length=64)


def _journal(service):
    return service.library.catalog.path.resolve().with_name("originals.db")


def reconnect(service, scope):
    """保留写入导致大小变化之前的本地路径身份，实际执行仍校验完整内容。"""
    service.index.registered = {}
    service.index.cleared = set()
    service.index.cloud_backups = set()
    if not service.index.root or not os.getenv("ZMUSIC_WRITE_ROOT"):
        return
    index = service.index
    for key, state in original_store.registry(_journal(service)).items():
        if state["scope"] != scope:
            continue
        if state.get("backups"):
            index.cloud_backups.add(key)
        if state.get("nasCleared"):
            index.cleared.add(key)
        index.registered[key] = state.get("status", "已备份")
        hits = index.by_name.get(state["relative"].casefold(), [])
        file = hits[0] if len(hits) == 1 else None
        if file and state["identity"] not in file.origins:
            prefix = state["prefix"]
            label = dict(index.rules).get(prefix)
            if label:
                file.origins[state["identity"]] = label
                index.matches[state["identity"]].append(file)


def _mapping(cfg, info, relative, stamp, record, aliases=()):
    require(len(aliases) <= 1, "来源目录大小写映射不唯一")
    candidates = []
    for m in cfg.mappings:
        for prefix, _ in m.sources():
            if (
                prefix in aliases
                or digest(prefix + "/" + relative, str(stamp[2])) == info["identity"]
                or (
                    record
                    and record["identity"] == info["identity"]
                    and record["prefix"] == prefix
                )
            ):
                candidates.append((prefix, m.remote_115_dir))
    if not candidates:
        require(
            any(p in ("", "/") for p in aliases)
            or info["identity"]
            in {digest(relative, str(stamp[2])), digest("/" + relative, str(stamp[2]))}
            or record
            and record["prefix"] in ("", "/")
            and info["identity"] == record["identity"],
            "来源身份不明确",
        )
        prefix = (
            record["prefix"]
            if record
            else (
                "/"
                if "/" in aliases
                or digest("/" + relative, str(stamp[2])) == info["identity"]
                else ""
            )
        )
        candidates = [
            (prefix, m.remote_115_dir)
            for m in cfg.mappings
            if m.enabled and m.local_enabled
        ]
    require(len(set(candidates)) == 1, "115 目录映射缺失或不唯一")
    prefix, remote = candidates[0]
    require(
        parts(remote)[0].casefold() not in ("music_bak", "zmusic302-writetest"),
        "目标映射与保留目录冲突",
    )
    return prefix, remote


def _roots(service):
    root = service.index.root
    writable = writeback._root("ZMUSIC_WRITE_ROOT")
    backup = writeback._root("ZMUSIC_BACKUP_ROOT") or writeback._root(
        "ZMUSIC_COPY_ROOT"
    )
    require(
        root and writable and writable.samefile(root) and backup,
        "请配置同一原曲目录的可写挂载及独立备份挂载",
    )
    for other in (root, writable):
        require(
            not (
                other.samefile(backup)
                or other.is_relative_to(backup)
                or backup.is_relative_to(other)
            ),
            "原曲和备份目录必须分离",
        )
    return writable, backup


@dataclass(frozen=True)
class _Selection:
    key: str
    source: Path
    backup: Path
    record: dict | None
    records: dict
    info: dict
    row: dict
    values: dict
    stamp: tuple
    writable: Path


def _locate(service, cmd):
    service._validate(cmd)
    writable, base = _roots(service)
    index = service.index
    items, _ = writeback._snapshot(
        service.library.catalog.path, cmd.scope, 0, cmd.track, index
    )
    require(items and "reason" not in items[0], "曲目身份异常")
    info = items[0]
    row, values = writeback._preview(info, index, index.root, cmd.session)
    require(row.get("path"), "缺少可核验的 NAS 原件，请重新扫描")
    if cmd.action == "write":
        if not values or not row.get("token"):
            blocked = [c["field"] for c in row["changes"] if c["review"]]
            reason = (
                "待复核字段 · " + ", ".join(blocked) if blocked else "当前无可写变更"
            )
            raise Failure(409, reason + "，请重新预览")
        require(
            cmd.token and cmd.token == row["token"],
            "文件属性、资料或待写标签与原预览不一致，请重新预览",
        )
    else:
        values = {}
    rel = row["path"]
    parts("/" + rel)
    source = writable / rel
    stamp = source_match.stamp(source, writable)
    require(stamp == index.files[rel].stamp, "可写挂载与预览身份不符")
    key = digest(cmd.scope, info["sid"])
    records = original_store.registry(_journal(service))
    record = records.get(key)

    backup_rel = record["backup"] if record else rel
    parts("/" + backup_rel)
    backup = base / backup_rel
    require(
        backup.is_relative_to(base)
        and backup.suffix.casefold() == source.suffix.casefold(),
        "首份备份路径异常",
    )
    return _Selection(
        key, source, backup, record, records, info, row, values, stamp, writable
    )


def _prepare(service, cmd, *, staged=False, resume=None):
    selected = _locate(service, cmd)
    key, source, backup = selected.key, selected.source, selected.backup
    info, row, values = selected.info, selected.row, selected.values
    record, stamp = selected.record, selected.stamp
    require(record or cmd.action in ("write", "check"), "没有可恢复的首次备份")
    sync = cmd.action in ("write", "sync") and sync_enabled(service.library.rt.cfg)
    require(cmd.action != "sync" or sync, "115 正式同步未启用")
    if record:
        require(
            not record.get("nasCleared") or cmd.action != "restore",
            "NAS 首份备份已清理",
        )
        require(
            cmd.action == "restore115" or not record.get("restorePending"),
            "115 恢复尚未完成，请重试恢复",
        )
        if record.get("switching"):
            require(
                resume and cmd.action == "sync" and record.get("activeTask") == resume,
                "上次云端切换未完成，需人工核对或在原任务重试失败项",
            )
        require(
            not record.get("staged")
            or cmd.action == "sync"
            or (cmd.action == "restore115" and record.get("restorePending")),
            "有待核验上传，请先单独重试 115",
        )
    index = service.index
    rel = row["path"]
    writable = selected.writable
    backup_rel = record["backup"] if record else rel
    if record and record["relative"].casefold() != rel.casefold():
        previous = writable / record["relative"]
        require(
            not os.path.lexists(previous)
            and not os.path.lexists(original_store.sidecar(previous)),
            "旧路径仍有文件，需人工复核",
        )
    require(
        not any(
            k != key
            and (
                r["relative"].casefold() == rel.casefold()
                or r["backup"].casefold() == backup_rel.casefold()
            )
            for k, r in selected.records.items()
        ),
        "路径已关联其他曲目",
    )
    cfg = service.library.rt.cfg
    prefix, remote = _mapping(
        cfg, info, rel, stamp, record, index.aliases.get(info["identity"], ())
    )
    current = original_store.check(
        source,
        backup,
        record,
        None if staged else row["bytes"],
        action=cmd.action,
        values=values,
    )
    if current["lrc"] or "lyrics" in values or (record and record["first"]["lrc"]):
        require(
            not any(
                other != rel
                and Path(other).with_suffix(".lrc").as_posix().casefold()
                == Path(rel).with_suffix(".lrc").as_posix().casefold()
                for other in index.files
            ),
            "多个音频共用同名歌词，需人工复核",
        )
    if sync:
        require(
            not record or record["relative"].casefold() == rel.casefold(),
            "路径变化，请先复核云端关联",
        )
        require(
            not (
                record
                and record["cloud"]["lrc"]
                and not current["lrc"]
                and "lyrics" not in values
            ),
            "云端歌词仍存在，请人工复核",
        )
    has_backup = record and not record.get("nasCleared")
    first = record["first"] if has_backup else current
    return (
        key,
        source,
        backup,
        values,
        {
            "scope": cmd.scope,
            "sync": sync,
            "skippedYear": bool(row.get("skippedYear"))
            if cmd.action == "write"
            else bool(cmd.action == "sync" and record and record.get("skippedYear")),
            "checkLyrics": sync and bool(current["lrc"] or "lyrics" in values),
            "action": cmd.action,
            "relative": rel,
            "backup": backup_rel,
            "sizes": {
                k: p.stat().st_size if p.exists() else None
                for k, p in (
                    ("audio", backup if has_backup else source),
                    ("lrc", original_store.sidecar(backup if has_backup else source)),
                )
            },
            "identity": info["identity"],
            "prefix": prefix,
            "remote": remote,
            "stamp": stamp,
            "version": digest(info, values),
            "current": current,
            "first": first,
            "record": record,
        },
    )


def resume_sync(service, cmd, task, account, deferred=None):
    """仅供原队列在持有单曲锁时复核中断的同步，禁止再次写 NAS。"""
    key, source, backup, _, plan = _prepare(service, cmd, resume=task)
    record = plan["record"]
    require(
        record["switching"]
        and record["cloud"]["account"] == account
        and record["cloud"]["root"] == plan["remote"]
        and record["identity"] == plan["identity"]
        and not record.get("nasCleared"),
        "中断任务账号、路径或首份备份变化",
    )
    plan.update(cloud=record["cloud"], task=task)
    if deferred is not None:
        deferred[cmd.track] = (key, source, backup, plan)
        return None
    return drive_sync.run(
        service.library.rt, _journal(service), key, source, backup, plan
    )


def _remote(service, plan):
    record = plan["record"] or {}

    async def inspect():
        async with asyncio.timeout(55):
            return await drive_check.inspect(
                service.library.rt.cfg,
                plan["remote"],
                Path(plan["relative"]),
                record.get("backups"),
                Path(plan["backup"]),
                plan["checkLyrics"],
                record.get("cloud"),
            )

    try:
        cloud = asyncio.run(inspect())
    except TimeoutError:
        from .write_guard import current

        if guard := current():
            guard.stop("115 目录查询", "请求超时")
        raise
    if plan["record"]:
        require(
            cloud == plan["record"]["cloud"], "115 账号、路径或文件已变化，需人工复核"
        )
    for kind in ("audio", "lrc"):
        if (
            kind in record.get("synced", {})
            or record.get("nasCleared")
            or record.get("resetFirst")
        ):
            continue
        item = cloud[kind]
        require(
            not item
            or (
                item["sha"] == plan["first"][kind]
                and item["size"] == plan["sizes"][kind]
            ),
            "115 原件与 NAS 修改前摘要不同，请复核",
        )
    return cloud


def execute(
    service,
    cmd,
    session,
    *,
    task=None,
    account=None,
    target="nas",
    expected=None,
    deferred=None,
):
    """无票据只读预检，持票时重新检查并串行执行单曲操作。"""
    require(service.guard.acquire(False), "整理任务进行中")
    try:
        require(
            task or cmd.action not in ("restore115", "clean"), "仅允许已确认的队列操作"
        )
        if cmd.action in ("inspect", "probe"):
            require(not cmd.ticket, "诊断不接受写入票据")
            selected = _locate(service, cmd)
            return original_diagnostics.report(
                _journal(service),
                selected.key,
                selected.source,
                selected.backup,
                selected.record,
                probe=cmd.action == "probe",
            )
        if cmd.action == "check":
            require(not cmd.ticket, "预检不执行写入")
            actual = cmd.model_copy(update={"action": "write"}) if cmd.token else cmd
            *_, values, plan = _prepare(service, actual)
            remote = _remote(service, plan)
            return {
                "message": drive_sync.preview(plan, remote, values),
                "remote": plan["remote"] + "/" + plan["relative"],
                "backup": plan["backup"],
            }
        ticket = service.pending
        service.pending = None
        binding = digest(session, cmd.model_dump(exclude={"ticket"}))
        if cmd.ticket:
            require(
                ticket
                and ticket[:2] == (cmd.ticket, binding)
                and time.monotonic() < ticket[2],
                "请重新双端预检",
            )
        key, source, backup, values, plan = _prepare(service, cmd)
        if expected is not None:
            require(digest(plan["record"]) == expected, "确认后备份记录已变化")
        cloud = _remote(service, plan)
        require(not account or account == cloud["account"], "115 账号已变化")
        fingerprint = digest(str(source), str(backup), plan, cloud)
        if not cmd.ticket:
            code = secrets.token_hex(24)
            service.pending = (code, binding, time.monotonic() + 300, fingerprint)
            return {
                "ticket": code,
                "backup": plan["backup"],
                "remote": plan["remote"] + "/" + plan["relative"],
                "sha": plan["current"]["audio"],
                "sync": plan["sync"],
                "message": drive_sync.preview(plan, cloud, values)
                if plan["sync"]
                else ("115 原件匹配" if cloud["audio"] else "115 缺失，待补传"),
                "reuse": bool(plan["record"]),
                "lyrics": bool(plan["current"]["lrc"]),
                "status": (plan["record"] or {}).get("status", ""),
            }
        require(fingerprint == ticket[3], "预检证据发生变化，请重新检查")
        plan["cloud"] = cloud

        def recheck(state=None):
            remote = _remote(service, plan) if state else cloud
            _, src, bak, _, fresh = _prepare(service, cmd, staged=state is not None)
            expected = {**plan, "record": state or plan["record"]}
            if task and "task" in plan:
                fresh["task"] = task
            fresh["cloud"] = remote
            require(
                src == source and bak == backup and fresh == expected,
                "切换前预检证据发生变化",
            )

        if task:
            plan["task"] = task
        if cmd.action in ("clean", "restore115"):
            from . import backup_actions

            recheck()
            args = (service.library.rt, _journal(service), key, source, backup, plan)
            if cmd.action == "clean":
                return {"message": backup_actions.clean(*args, target)}
            detail = backup_actions.restore(*args)
            return {"message": detail, "synced": detail.startswith("115 已恢复")}
        if cmd.action == "sync":
            recheck()
            result = {"message": "NAS 已核验", "backup": plan["backup"]}
        else:
            result = original_store.execute(
                _journal(service), key, source, backup, plan, values, recheck
            )
        service.session = ""
        if plan["sync"] and deferred is not None:
            deferred[cmd.track] = (key, source, backup, plan)
            return result
        if plan["sync"]:
            outcome = drive_sync.run(
                service.library.rt, _journal(service), key, source, backup, plan
            )
            result["synced"] = outcome.startswith("双端已同步")
            result["message"] = (
                result["message"]
                .removesuffix(" · 115 待同步")
                .removesuffix(" · 双端一致")
                + " · "
                + outcome
            )
        if plan["skippedYear"]:
            result["message"] += " · 部分字段已写入，保留原年份"
        return result
    except Failure:
        raise
    except (sqlite3.Error, httpx.HTTPError, AttributeError, *MEDIA_ERRORS) as exc:
        raise Failure(
            409, "单曲操作停止，请复核挂载、授权及备份状态 · " + type(exc).__name__
        ) from None
    finally:
        service.guard.release()
