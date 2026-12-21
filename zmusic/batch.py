"""批量任务控制器。全局串行逐曲执行，复用单曲服务的来源互斥锁。"""

import asyncio
import json
import sqlite3
from typing import Literal

from pydantic import Field

from . import batch_store as data
from . import enrichment, matching
from .online import Request
from .settings import Failure, Model


class BatchRequest(Model):
    """受管理端登录保护的批量操作。只接受当前分区内的摘要标识。"""

    action: Literal[
        "options",
        "preview",
        "start",
        "pause",
        "resume",
        "retry",
        "cancel",
        "view",
        "rollback",
        "reviewed",
    ]
    scope: str = Field(pattern=r"^[0-9a-f]{1,64}$")
    batch: int = Field(default=0, ge=0, le=2147483647)
    fields: list[str] = Field(
        default_factory=lambda: list(matching.FIELDS), max_length=8
    )
    ids: list[str] = Field(default_factory=list, max_length=5000)
    sid: str = Field(default="", max_length=256)
    folder: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")
    album: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")
    token: str = Field(default="", max_length=64)
    delay: int = Field(default=2, ge=1, le=60)
    auto: bool = False
    incremental: bool = True
    source: str = Field(default="", max_length=20)
    score: int = Field(default=0, ge=0, le=100)
    conflict: str = Field(default="", max_length=32)
    status: str = Field(default="", max_length=12)
    page: int = Field(default=0, ge=0, le=1000000)


class Batches:
    """与资料库恢复操作互斥。进程退出时保留数据库中的未完成队列。"""

    def __init__(self, online):
        self.online = online
        self.library = online.library
        self.db = online.db
        self.job = None
        self.current = None

    async def execute(self, cmd):
        """仅在队列状态提交后启动后台执行，控制命令不占用网络锁。"""
        async with self.library.control:
            if self.library.restoring:
                raise Failure(409, "busy")
            if cmd.action == "view":
                return await self.db(data.view, cmd)
            if cmd.action == "options":
                return await self.db(data.options, cmd.scope)
            if cmd.action == "preview":
                return await self.db(data.plan, cmd)
            if cmd.action == "reviewed":
                await self.db(data.reviewed, cmd)
                return {"ok": True}
            running = self.job and not self.job.done()
            if running and cmd.action in ("start", "resume", "retry"):
                raise Failure(409, "busy")
            result = await self.db(
                data.plan if cmd.action == "start" else data.transition, cmd
            )
            if cmd.action == "rollback":
                return result
            if cmd.action in ("pause", "cancel") and running and self.current == result:
                self.job.cancel()
                await asyncio.gather(self.job, return_exceptions=True)
            if cmd.action in ("start", "resume", "retry"):
                self.current = result
                self.job = asyncio.create_task(self._run(cmd.scope, result))
                self.library.batch_job = self.job
            return {"batch": result}

    async def _run(self, scope, bid):
        failures = 0
        try:
            while work := await self.db(data.next_item, scope, bid):
                item, opt, prefs = work
                status = await self._item(scope, item, opt, prefs)
                failures = failures + 1 if status == "失败" else 0
                if not await self.db(data.has_pending, bid):
                    return
                if failures >= 3:
                    await self.db(data.halt, bid, "连续三首失败，请检查来源后继续")
                    return
                await asyncio.sleep(opt["delay"] * (2**failures))
        except Exception as exc:  # noqa: BLE001 — 后台任务只暴露安全分类
            reason = exc.code if isinstance(exc, Failure) else "storage_error"
            try:
                await self.db(data.halt, bid, reason)
            except (OSError, sqlite3.Error, Failure):
                # 恢复存储并重启时由 Catalog 将运行中的任务转为中断。
                return

    async def _item(self, scope, item, opt, prefs):
        cmd = Request(
            action="search",
            scope=scope,
            sid=item["sid"],
            version=item["version"],
            auto=opt["auto"],
        )
        try:
            snap = await self.db(enrichment.snapshot, scope, cmd.sid)
            if snap["version"] != cmd.version:
                raise Failure(409, "selection_changed")
            rows, errors, allowed = await self.online.candidates(
                cmd, snap, prefs, batch=True
            )
            targets = json.loads(item["fields"])
            fields = [k for k in allowed if k in targets]
            reason = "、".join(f"{s} · {code}" for s, code in errors.items())
            if not rows:
                status = "失败" if errors else "跳过"
                reason = reason or "没有匹配候选"
            elif not fields or set(fields) != set(targets):
                status = "待复核"
            else:
                status = "成功"
            if fields:
                reason = "已补 " + "、".join(
                    matching.LABELS.get(
                        k,
                        {
                            "lyrics": "歌词",
                            "coverArt": "封面",
                            "albumArtist": "专辑艺术家",
                        }.get(k, k),
                    )
                    for k in fields
                )
            await self.db(data.finish, cmd, item, rows, fields, status, reason)
        except Failure as exc:
            if exc.code == "selection_changed" and cmd.version == (
                await self.db(_version, scope, cmd.sid)
            ):
                # 运行期来源配置变更时保留未完成项。
                raise
            status = "跳过" if exc.code == "selection_changed" else "失败"
            await self.db(data.finish, cmd, item, [], [], status, exc.code)
        return status


def _version(db, scope, sid):
    try:
        return enrichment.snapshot(db, scope, sid)["version"]
    except Failure:
        return None
