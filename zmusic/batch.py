"""批量任务控制器。全局串行逐曲执行，复用单曲服务的来源互斥锁。"""

import asyncio
import json
import sqlite3
from collections import defaultdict, Counter
from typing import Literal

from pydantic import Field

from . import (
    field_policy,
    fill_stats,
    album_match,
    diagnosis,
    enrichment,
    matching,
    replay,
    rescore,
)
from . import batch_store as data
from .online import Request, requests_made
from .settings import Failure, Model


class BatchRequest(Model):
    """受管理端登录保护的批量操作。只接受当前分区内的摘要标识。"""

    action: Literal[
        "policy_save",
        "options",
        "series",
        "groups",
        "group_apply",
        "preview",
        "rescore_preview",
        "rescore_start",
        "report",
        "statistics",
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
    levels: dict[str, str] = Field(default_factory=dict, max_length=9)
    previous: dict[str, str] = Field(default_factory=dict, max_length=9)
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
    baseline: int = Field(default=0, ge=0, le=2147483647)
    joint: bool = False
    album_search: bool = False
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
            if cmd.action == "policy_save":
                return await self.db(field_policy.save, cmd)
            if cmd.action == "series":
                from .series import report

                return await self.db(report, cmd)
            if cmd.action in ("groups", "group_apply"):
                from .album_review import review

                if cmd.action == "group_apply" and self.job and not self.job.done():
                    raise Failure(409, "busy")
                return await self.db(review, cmd)
            if cmd.action == "view":
                return await self.db(data.view, cmd)
            if cmd.action == "options":
                return await self.db(data.options, cmd.scope)
            if cmd.action in ("report", "statistics"):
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
        cache = fill_stats.ResponseCache()
        failures = 0
        self.book = None
        try:
            while work := await self.db(data.next_item, scope, bid):
                item, opt, prefs = work
                item["network"] = []
                item["stats"] = defaultdict(Counter)
                stat_token = fill_stats.context.set((cache, item["stats"]))
                token = requests_made.set(item["network"])
                try:
                    status, requested = await self._item(scope, item, opt, prefs)
                finally:
                    requests_made.reset(token)
                    fill_stats.context.reset(stat_token)
                if opt.get("automaticRetry") and set(
                    item.get("errors", {}).values()
                ) & (diagnosis.TRANSIENT | {"source_restricted"}):
                    from .health import stop

                    await self.db(stop, bid)
                    return
                failures = failures + 1 if status == "失败" else 0
                if not await self.db(data.has_pending, bid):
                    return
                if failures >= 3:
                    await self.db(data.halt, bid, "连续三首失败，请检查来源后继续")
                    return
                if requested and item["network"]:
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
            self.book = None

    async def _gather(self, cmd, opt, snap, prefs, item, targets):
        """离线、本地专辑、发行标识、整专辑、单曲逐级补查，已满足的字段无需重复检索。"""
        local = snap["local"]
        mode = opt.get("mode", "strict")
        parent = opt.get("parent")
        rows = rescore.rank(local, json.loads(item["candidates"])) if parent else []
        errors = {}

        def missing():
            accepted, reasons = rescore.decide(local, rows, targets, mode)
            gaps = set(targets) - set(accepted) - field_policy.passive(local, opt)
            if reasons.get("lyrics") == "纯音乐":
                gaps.discard("lyrics")
            if opt.get("automaticRetry"):
                gaps &= diagnosis.supported(prefs)
                gaps -= {k for k, v in reasons.items() if v in diagnosis.NO_RETRY}
            return gaps

        if not targets:
            return rows, errors
        if parent:
            gaps = missing()
            target = rescore.detail_target(
                local, rows, gaps, set(opt["details"]).intersection(prefs)
            )
            if target:
                try:
                    detail = await self.online.resources(
                        cmd,
                        local,
                        target,
                        cover="coverArt" in gaps,
                        lyrics="lyrics" in gaps,
                    )
                    if "lyrics" not in gaps:
                        detail.pop("lyrics", None)
                    rows = rescore.rank(local, [detail, *rows])
                except Failure as exc:
                    errors[target["source"]] = exc.code
            if not opt.get("search"):
                return rows, errors
            gaps = missing()
            if gaps and mode != "strict":
                eligible = [r for r in rows if r["source"] in prefs]
                await self.online._album_data(
                    cmd, local, eligible, prefs, gaps, self.albums, errors
                )
                rows = rescore.rank(local, rows)
        gaps = missing()
        if self.book and mode != "strict" and opt.get("albumSearch") and gaps:
            extra, problems = await self.book.lookup(
                self.online, cmd, snap, prefs, gaps
            )
            errors.update(problems)
            rows = rescore.rank(local, rows + extra)
            gaps = missing()
        if gaps:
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
                if exc.code != "invalid_keyword" or not rows:
                    raise
                errors["检索"] = exc.code
            else:
                errors.update(problems)
                rows = rescore.rank(local, rows + fresh)
        return rows, errors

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
            if (
                (mode != "strict" or "coverArt" in targets)
                and opt["auto"]
                and self.book is None
            ):
                self.book = await self.db(album_match.Book, scope)
            reuse = (
                self.book.select(snap, targets, strict=mode == "strict")
                if self.book and opt["auto"]
                else {}
            )
            if reuse:
                item["peers"] = list(self.book.groups[self.book.track[snap["track"]]])
            pending = [k for k in targets if k not in reuse]
            rows, errors = await self._gather(cmd, opt, snap, prefs, item, pending)
            requested = bool(item.get("network")) or bool(
                errors and not opt.get("parent")
            )
            fields, reasons = rescore.decide(local, rows, pending, mode)
            fields.update(reuse)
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
            if (
                opt["auto"]
                and reasons.get("lyrics") in ("无候选", "无字段候选", "暂无歌词")
                and diagnosis.relevant(errors, {"lyrics": reasons["lyrics"]}, prefs)
            ):
                item["problems"]["lyrics"] = "歌词检索失败"
            if opt["auto"]:
                active = field_policy.unresolved(local, opt, reasons)
                item["passive"] = reasons.keys() - active.keys()
                reasons = active
            relevant = diagnosis.relevant(errors, reasons, prefs)
            item["retry"] = [
                s for s, code in relevant.items() if code in diagnosis.TRANSIENT
            ]
            if not opt["auto"]:
                fields = {}
            notes = [f"{s} · {code}" for s, code in errors.items()]
            if not targets and opt.get("parent"):
                status = "成功"
                notes.append("按策略忽略")
            elif opt["auto"] and not reasons and set(targets) - fields.keys():
                status = "成功"
                notes.append(
                    "仅余可选碟号"
                    if set(targets) - fields.keys() == {"discNumber"}
                    else "仅余可选字段"
                )
            elif not rows and not fields:
                status = "失败" if errors else "待复核"
                if (
                    opt["auto"]
                    and mode != "strict"
                    and ("mb" in relevant or "source_cooling" in relevant.values())
                ):
                    status = "待复核"
                if not errors:
                    notes.append("没有匹配候选")
            elif not fields or set(fields) != set(targets):
                status = "待复核"
                notes.extend(sorted(set(reasons.values())))
                if not opt["auto"]:
                    notes.append("仅生成候选")
            else:
                status = "成功"
            if status == "待复核" and (mode != "strict" or opt.get("reclassify")):
                item["route"] = rescore.route(rows, reasons, relevant, opt["auto"])
            if fields:
                notes.insert(0, "已补 " + "、".join(rescore.LABELS[k] for k in fields))
                if "coverArt" in reuse:
                    notes.append("同专辑继承封面")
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
