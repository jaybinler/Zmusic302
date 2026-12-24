"""批量任务控制器。全局串行逐曲执行，复用单曲服务的来源互斥锁。"""

import asyncio
import json
import sqlite3
from typing import Literal

from pydantic import Field

from . import batch_store as data
from . import diagnosis, enrichment, matching, replay, rescore
from .online import Request, requests_made
from .settings import Failure, Model


class BatchRequest(Model):
    """受管理端登录保护的批量操作。只接受当前分区内的摘要标识。"""

    action: Literal[
        "options",
        "preview",
        "rescore_preview",
        "rescore_start",
        "report",
        "start",
        "pause",
        "resume",
        "retry",
        "cancel",
        "view",
        "rollback",
        "reviewed",
        "reviewState",
        "ignore",
        "reopen",
        "rollbackPreview",
    ]
    scope: str = Field(pattern=r"^[0-9a-f]{1,64}$")
    batch: int = Field(default=0, ge=0, le=2147483647)
    fields: list[str] = Field(
        default_factory=lambda: list(matching.FIELDS), max_length=8
    )
    ids: list[str] = Field(default_factory=list, max_length=5000)
    sid: str = Field(default="", max_length=256)
    scan: int = Field(default=0, ge=0, le=2**63 - 1)
    request_id: str = Field(default="", pattern=r"^[a-f0-9]{0,64}$")
    selected: bool = False
    linked: bool = False
    scan_query: str = Field(default="", max_length=128)
    scan_change: Literal["", "新增", "变化", "未变化", "重新核实"] = ""
    scan_field: str = Field(default="", max_length=32)
    folder: str = Field(default="", pattern=r"^[0-9a-f]{0,64}$")
    album: str = Field(default="", pattern=r"^([0-9a-f]{0,64}|unknown)$")
    token: str = Field(default="", max_length=64)
    delay: int = Field(default=2, ge=1, le=60)
    auto: bool = False
    mode: Literal["strict", "smart", "relaxed"] = "smart"
    search: bool = False
    resources: bool = False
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
            if cmd.action == "report":
                return await self.db(replay.report, cmd)
            if cmd.action == "rescore_preview":
                return await self.db(replay.plan, cmd)
            if cmd.action == "preview":
                return await self.db(data.plan, cmd)
            if cmd.action == "rollbackPreview":
                return await self.db(data.rollback_preview, cmd)
            if cmd.action in ("reviewState", "reviewed", "ignore", "reopen"):
                from . import followup

                if cmd.action == "reviewState":
                    return await self.db(followup.detail, cmd)
                state = await self.db(followup.decide, cmd)
                self.online.invalidate_review(cmd)
                return state
            if cmd.action == "start" and cmd.request_id:
                from .workspace import previous

                existing = await self.db(previous, cmd.scope, "batch", cmd.request_id)
                if existing:
                    return {"batch": existing}
            running = self.job and not self.job.done()
            if running and cmd.action in ("start", "rescore_start", "resume", "retry"):
                raise Failure(409, "busy")
            result = await self.db(
                replay.plan
                if cmd.action == "rescore_start"
                else data.plan
                if cmd.action == "start"
                else data.transition,
                cmd,
            )
            if cmd.action == "rollback":
                return result
            if cmd.action in ("pause", "cancel") and running and self.current == result:
                self.job.cancel()
                await asyncio.gather(self.job, return_exceptions=True)
            if cmd.action in ("start", "rescore_start", "resume", "retry"):
                self.current = result
                self.job = asyncio.create_task(self._run(cmd.scope, result))
                self.library.batch_job = self.job
            return {"batch": result}

    async def dispatch(self):
        """串行领取已提交的自动补全请求，未领取的请求在重启后继续。"""
        while True:
            await asyncio.sleep(3)
            try:
                async with self.library.control:
                    if (
                        self.library.restoring
                        or self.job
                        and not self.job.done()
                        or not self.library.catalog.path.exists()
                    ):
                        continue
                    claimed = await self.db(data.claim)
                    if claimed:
                        scope, self.current = claimed
                        self.job = asyncio.create_task(self._run(scope, self.current))
                        self.library.batch_job = self.job
            except (OSError, sqlite3.Error, Failure):
                continue

    async def _run(self, scope, bid):
        self.albums = {}
        failures = 0
        try:
            while work := await self.db(data.next_item, scope, bid):
                item, opt, prefs = work
                item["network"] = []
                token = requests_made.set(item["network"])
                try:
                    status, requested = await self._item(scope, item, opt, prefs)
                finally:
                    requests_made.reset(token)
                failures = failures + 1 if status == "失败" else 0
                if not await self.db(data.has_pending, bid):
                    return
                if failures >= 3:
                    await self.db(data.halt, bid, "连续三首失败，请检查来源后继续")
                    return
                if requested:
                    await asyncio.sleep(opt["delay"] * (2**failures))
        except Exception as exc:  # noqa: BLE001 — 后台任务只暴露安全分类
            reason = exc.code if isinstance(exc, Failure) else "storage_error"
            try:
                await self.db(data.halt, bid, reason)
            except (OSError, sqlite3.Error, Failure):
                # 恢复存储并重启时由 Catalog 将运行中的任务转为中断。
                return

        finally:
            self.albums.clear()

    async def _item(self, scope, item, opt, prefs):
        cmd = Request(
            action="search",
            scope=scope,
            sid=item["sid"],
            version=item["version"],
            auto=opt["auto"],
        )
        requested = not opt.get("parent")
        try:
            snap = await self.db(enrichment.snapshot, scope, cmd.sid)
            if snap["version"] != cmd.version or not item.get("valid", True):
                await self.db(data.finish, cmd, item, [], {}, "跳过", "记录已变化")
                return "跳过", False
            targets = json.loads(item["fields"])
            local = snap["local"]
            mode = opt.get("mode", "strict")
            if opt.get("parent"):
                rows = rescore.rank(local, json.loads(item["candidates"]))
                errors = {}
                cached, _ = rescore.decide(local, rows, targets, mode)
                target = rescore.detail_target(
                    local,
                    rows,
                    set(targets) - set(cached),
                    set(opt["details"]).intersection(prefs),
                )
                if target:
                    requested = True
                    try:
                        detail = await self.online.resources(cmd, local, target)
                        # 补封面时由 SDK 一并返回的歌词不参与已有歌词的重新竞争。
                        if "lyrics" in cached:
                            detail.pop("lyrics", None)
                        rows = rescore.rank(
                            local, [detail if r is target else r for r in rows]
                        )
                    except Failure as exc:
                        errors[target["source"]] = exc.code
                if opt.get("search"):
                    accepted, _ = rescore.decide(local, rows, targets, mode)
                    gaps = set(targets) - set(accepted)
                    if gaps and mode != "strict":
                        # 先按已匹配的发行标识查曲序和署名，避免为同一专辑重复关键词检索。
                        eligible = [r for r in rows if r["source"] in prefs]
                        await self.online._album_data(
                            cmd, local, eligible, prefs, gaps, self.albums, errors
                        )
                        requested = requested or bool(item.get("network"))
                        rows = rescore.rank(local, rows)
                        accepted, _ = rescore.decide(local, rows, targets, mode)
                        gaps = set(targets) - set(accepted)
                    if gaps:
                        requested = True
                        try:
                            fresh, problems, _ = await self.online.candidates(
                                cmd,
                                snap,
                                prefs,
                                batch=True,
                                targets=gaps,
                                mode=mode,
                                albums=self.albums,
                            )
                        except Failure as exc:
                            if exc.code != "invalid_keyword":
                                raise
                            errors["检索"] = exc.code
                        else:
                            errors.update(problems)
                            rows = rescore.rank(local, rows + fresh)
            else:
                rows, errors, _ = await self.online.candidates(
                    cmd,
                    snap,
                    prefs,
                    batch=True,
                    targets=targets,
                    mode=mode,
                    albums=self.albums,
                )
                rows = rescore.rank(local, rows)
            fields, reasons = rescore.decide(local, rows, targets, mode)
            for r in rows:
                for k, key in (("coverArt", "coverError"), ("lyrics", "lyricError")):
                    if k in reasons and r.get(key) and r.get("loaded") is not False:
                        errors.setdefault(r["source"], r[key])
            item["errors"] = errors
            item["problems"] = (
                diagnosis.field_reasons(rows, reasons)
                if opt["auto"]
                else dict.fromkeys(targets, "仅生成候选")
            )
            relevant = diagnosis.relevant(errors, reasons, prefs)
            item["retry"] = [
                s for s, code in relevant.items() if code in diagnosis.TRANSIENT
            ]
            if not opt["auto"]:
                fields = {}
            notes = [f"{s} · {code}" for s, code in errors.items()]
            if not rows:
                status = "失败" if errors else "待复核"
                if not errors:
                    notes.append("没有匹配候选")
            elif not fields or set(fields) != set(targets):
                status = "待复核"
                notes.extend(sorted(set(reasons.values())))
                if not opt["auto"]:
                    notes.append("仅生成候选")
            else:
                status = "成功"
            if status == "待复核" and mode != "strict":
                item["route"] = rescore.route(rows, reasons, relevant, opt["auto"])
            if fields:
                notes.insert(0, "已补 " + "、".join(rescore.LABELS[k] for k in fields))
            await self.db(
                data.finish, cmd, item, rows, fields, status, "；".join(notes)
            )
        except Failure as exc:
            if exc.code == "source_disabled":
                raise
            if exc.code == "selection_changed" and cmd.version == (
                await self.db(_version, scope, cmd.sid)
            ):
                # 运行期来源配置变更时保留未完成项。
                raise
            status = "跳过" if exc.code == "selection_changed" else "失败"
            item["problems"] = dict.fromkeys(
                json.loads(item["fields"]),
                "检索词无效" if exc.code == "invalid_keyword" else "未能完成字段校验",
            )
            await self.db(data.finish, cmd, item, [], [], status, exc.code)
        return status, requested


def _version(db, scope, sid):
    try:
        return enrichment.snapshot(db, scope, sid)["version"]
    except Failure:
        return None
