"""目录批次仅合并相同父目录的操作。每次写入前登记意图，写入后逐曲核实。"""

import asyncio
import secrets
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import PurePosixPath

import httpx

from . import cloud, drive_check, drive_recovery, drive_resume, drive_sync, write_guard
from .drive_check import require
from .settings import Failure, sync_enabled
from .storage import digest

_ERRORS = (
    Failure,
    httpx.HTTPError,
    ValueError,
    KeyError,
    TypeError,
    OSError,
    sqlite3.Error,
)


def partition(rows, selection):
    """按本地父目录稳定分组，只持久化批次编号，不持久化路径。"""
    if len(rows) < 2:
        return {}
    folders = defaultdict(list)
    for track, *_ in sorted(rows):
        folders[PurePosixPath(selection[track][1]).parent].append(track)
    parts = {}
    number = 0
    for tracks in folders.values():
        for start in range(0, len(tracks), 20):
            number += 1
            parts.update((track, number) for track in tracks[start : start + 20])
    return parts


def count(db, job, requests):
    """累加队列实际发送的控制接口请求次数，不含 OSS 文件流和 CDN 分段。"""
    db.execute(
        """INSERT INTO directory_stats VALUES(?,?) ON CONFLICT(job) DO UPDATE
        SET requests=requests+excluded.requests""",
        (job, requests),
    )


def reason(exc):
    """仅对外返回审核过的消息或异常类型。"""
    return exc.code if isinstance(exc, Failure) else type(exc).__name__


class _Group:
    def __init__(self, tasks, results, running, client, uid):
        self.tasks = tasks
        self.results = results
        self.running = running
        self.client = client
        self.uid = uid
        self.files = {t: {} for t in tasks}
        self.new = {t: dict(t.old) for t in tasks}
        for t in tasks:
            t.client = client

    def active(self):
        return [t for t in self.tasks if self.tasks[t] not in self.results]

    async def fail(self, t, exc):
        guard = write_guard.current()
        if isinstance(exc, httpx.TransportError):
            guard.stop(t.phase, "网络异常")
        if guard.reason:
            raise exc
        msg = reason(exc)
        if t.steps and t.state.get("switching"):
            try:
                await drive_recovery.reverse(self.client, t.steps)
                await t.verify(t.old, t.state.get("backups", {}))
                t.state["switching"] = False
                msg += " · 已回退"
            except Exception:
                if guard.reason:
                    raise
                msg += " · 回退待人工复核"
            finally:
                drive_sync._invalidate(t.rt, t.paths["audio"])
        # 无法确定中断点时，最新日志仍须保留上次切换证据。
        if t.steps or not t.state.get("switching"):
            t.log(msg)
        self.results[self.tasks[t]] = ("failed", "NAS 已核验 · " + msg)

    async def stage(self):
        cache = {}
        for t in self.active():
            if not self.running():
                return False
            try:
                t.local()
                if t.state.get("switching"):
                    self.new[t] = await drive_resume.reconcile(t, cache)
                    t.state["switching"] = bool(t.steps)
                else:
                    await t.verify(t.old, t.backups, cache)
                for k, sha in t.target.items():
                    if sha == (self.new[t][k] or {}).get("sha"):
                        continue
                    require(sha, "禁止自动删除云端歌词")
                    self.files[t][k] = await t.stage(k, cache)
                    await asyncio.sleep(1)
            except _ERRORS as exc:
                await self.fail(t, exc)
                cache = {}
        cache = {}
        for t in self.active():
            try:
                t.local()
                await t.verify(self.new[t], t.backups, cache)
                for k, (temp, parent, size) in self.files[t].items():
                    item = await drive_check._lookup(
                        self.client, cache, str(temp), t.staged[k]
                    )
                    self.files[t][k] = t.confirm_stage(k, temp, parent, size, item)
            except _ERRORS as exc:
                await self.fail(t, exc)
                cache = {}
        return self.running()

    async def change(self, k, mode):
        cache = {}
        steps = []
        for t in self.active():
            if k not in self.files[t]:
                continue
            path = t.paths[k]
            old = self.new[t][k]
            first = k not in t.synced or k in t.state.get("renew", [])
            if mode != "install" and (not old or first != (mode == "backup")):
                continue
            try:
                t.local()
                await t.verify(self.new[t], t.backups, cache)
                temp, item = self.files[t][k]
                require(
                    await drive_check._lookup(self.client, cache, str(temp), item)
                    == item,
                    "临时文件变化",
                )
                if mode != "install":
                    require(
                        await drive_check._lookup(self.client, cache, str(path)) == old,
                        "115 切换前原件变化",
                    )
                if mode == "backup":
                    dst = t.saved[k]
                    parent = await drive_recovery.directory(
                        self.client, dst.parent, True, cache=cache
                    )
                    step = (path, dst, old, parent)
                elif mode == "retire":
                    dst = path.with_name(
                        "z302-old-" + secrets.token_hex(16) + path.suffix
                    )
                    step = (path, dst, old, old["parent"])
                else:
                    dst = path
                    step = (temp, path, item, item["parent"])
                require(
                    await drive_check._lookup(self.client, cache, str(dst)) is None,
                    "切换目标已占用",
                )
                steps.append((t, step))
            except _ERRORS as exc:
                await self.fail(t, exc)
                cache = {}
        if not steps:
            return
        ids = [s[2]["id"] for _, s in steps]
        require(
            len(set(ids)) == len(ids) and len({s[3] for _, s in steps}) == 1,
            "批量目标或文件身份冲突",
        )
        for t, step in steps:
            t.local()
            t.intent(*step)
            drive_sync._invalidate(t.rt, t.paths["audio"])
        if mode == "backup":
            data = {f"fid[{i}]": fid for i, fid in enumerate(ids)}
            await drive_recovery._post(
                self.client, "move", {"pid": steps[0][1][3], **data}
            )
        else:
            data = {
                f"files_new_name[{item['id']}]": dst.name
                for _, (_, dst, item, _) in steps
            }
            await drive_recovery._post(self.client, "batch_rename", data)
        cache = {}
        for t, (src, dst, item, parent) in steps:
            try:
                expected = {**item, "parent": parent}
                require(
                    await drive_check._lookup(self.client, cache, str(src)) is None
                    and await drive_check._lookup(self.client, cache, str(dst))
                    == expected,
                    "115 批量切换未确认",
                )
                if mode == "install":
                    self.new[t][k] = expected
                    t.synced[k] = item["sha"]
                else:
                    self.new[t][k] = None
                    if mode == "backup":
                        t.backups[k] = expected
                    else:
                        t.cleanup.append((dst, expected))
            except _ERRORS as exc:
                await self.fail(t, exc)
                cache = {}

    async def finish(self):
        cache = {}
        for t in self.active():
            try:
                t.local()
                await t.verify(self.new[t], t.backups, cache)
                await t.play(self.uid, self.new[t], self.files[t])
            except _ERRORS as exc:
                await self.fail(t, exc)
                cache = {}
        cache = {}
        for t in self.active():
            try:
                await t.verify(self.new[t], t.backups, cache)
                t.commit(self.new[t])
                self.results[self.tasks[t]] = (
                    "done",
                    "NAS 已核验 · 双端已同步 · 分段验证通过",
                )
            except _ERRORS as exc:
                await self.fail(t, exc)
                cache = {}
        for t, track in self.tasks.items():
            if self.results[track][0] != "done":
                continue
            for path, item in t.cleanup:
                try:
                    await t.verify(t.state["cloud"], t.backups)
                    await drive_recovery.discard(self.client, path, item)
                except Exception:
                    self.results[track] = (
                        "done",
                        "双端已同步 · 分段验证通过 · 临时旧版待清理",
                    )
                    if write_guard.current().reason:
                        raise

    async def apply(self):
        if not await self.stage():
            return
        # 首次切换开始后保持同一目录的小批次完整，暂停在安全边界生效。
        for k in ("audio", "lrc"):
            for mode in ("backup", "retire", "install"):
                await self.change(k, mode)
        await self.finish()
        for t, track in self.tasks.items():
            state, msg = self.results[track]
            if state == "done" and t.state.get("skippedYear"):
                self.results[track] = (state, msg + " · 部分字段已写入，保留原年份")


async def _sync(rt, db, deferred, results, running):
    guard = write_guard.current()
    guard.phase = "目录批次复核"
    guard.album.clear()
    cfg = rt.cfg
    async with httpx.AsyncClient(trust_env=False, timeout=15) as auth:
        cookie, uid = await cloud._authorize(auth, cfg.tgtodrive)
    require(rt.cfg is cfg, "同步配置已变化")
    groups = defaultdict(dict)
    for track, args in deferred.items():
        task = drive_sync._Task(rt, db, *args)
        require(
            digest(uid) == task.old["account"]
            and (
                not task.state.get("switching")
                or args[-1]["record"]
                and args[-1]["record"].get("switching")
                and args[-1]["record"].get("activeTask") == args[-1]["task"]
            ),
            "115 账号或切换状态变化",
        )
        groups[task.paths["audio"].parent, task.saved["audio"].parent][task] = track
    async with httpx.AsyncClient(
        trust_env=False,
        timeout=20,
        headers={"Cookie": cookie, "User-Agent": drive_sync.UA},
    ) as client:
        for tasks in groups.values():
            if not running():
                return
            await _Group(tasks, results, running, client, uid).apply()


def run(rt, path, deferred, results, running):
    """串行执行已在本地完成复核的目录批次，返回逐首结果。"""
    require(
        sync_enabled(rt.cfg) and not path.is_symlink() and path.is_file(),
        "同步配置或登记库异常",
    )
    with closing(sqlite3.connect(path, timeout=2)) as db:
        asyncio.run(_sync(rt, db, deferred, results, running))
