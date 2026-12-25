"""串行领取验证样本。每首提交一次，重启后由管理员确认继续。"""

import asyncio
import json
import re
import sqlite3
import time

import httpx

from . import acoustid, album_match, fingerprint, health, rescore, validation
from .settings import Failure
from .storage import digest


def _transition(db, cmd, version):
    row = validation.job(db, cmd)
    if cmd.action == "start":
        if (
            row["state"] != "已固定"
            or not cmd.consent
            or not cmd.selected
            or not (cmd.fingerprint or cmd.ids or cmd.albums)
        ):
            raise Failure(400, "invalid_input")
        tracks = {
            r[0]
            for r in db.execute(
                "SELECT track FROM trial_items WHERE trial=?", (cmd.trial,)
            )
        }
        if not set(cmd.selected) <= tracks:
            raise Failure(409, "selection_changed")
        opt = dict(
            selected=cmd.selected,
            sources=sorted(_sources(db)),
            useAc=bool(version),
            albums=cmd.albums,
            ids=cmd.ids,
            fingerprint=cmd.fingerprint,
            seconds=cmd.seconds,
            mib=cmd.mib,
        )
        db.execute(
            "UPDATE trial_items SET result=? WHERE trial=? AND track NOT IN (SELECT value FROM json_each(?))",
            (json.dumps({"status": "未选中"}), cmd.trial, json.dumps(cmd.selected)),
        )
    elif row["state"] in ("已取消", "中断", "退避", "授权失效"):
        opt = json.loads(row["options"])
    else:
        raise Failure(409, "busy")
    if opt["fingerprint"] and not version:
        raise Failure(409, "source_disabled")
    opt["version"] = version if opt.get("useAc", True) else ""
    db.execute(
        "UPDATE trials SET state='运行中',options=? WHERE id=?",
        (json.dumps(opt), cmd.trial),
    )
    return opt


def _cache(db, key, result=None):
    if result is None:
        row = db.execute(
            "SELECT result FROM recognition_cache WHERE key=? AND expires>unixepoch()",
            (key,),
        ).fetchone()
        return json.loads(row[0]) if row else None
    db.execute("DELETE FROM recognition_cache WHERE expires<=unixepoch()")
    db.execute(
        "INSERT OR REPLACE INTO recognition_cache VALUES(?,unixepoch()+604800,?)",
        (key, json.dumps(result)),
    )


def _next(db, trial, scope):
    row = db.execute(
        """SELECT i.sample,t.identity,t.review,i.result FROM trial_items i JOIN tracks t ON t.id=i.track
      WHERE trial=? AND t.scope=? AND (result IS NULL OR json_extract(result,'$.pending')=1) ORDER BY track LIMIT 1""",
        (trial, scope),
    ).fetchone()
    if row:
        s = json.loads(row[0])
        return (
            s,
            not row[2] and s["identity"] == row[1],
            json.loads(row[3] or "{}").get("metrics", {}),
        )


def _album(db, trial, group):
    return db.execute(
        "SELECT songs,result FROM trial_albums WHERE trial=? AND album=?",
        (trial, group),
    ).fetchone()


def _sources(db):
    return {
        r[0] for r in db.execute("SELECT source FROM online_sources WHERE enabled=1")
    }


def _ids(result):
    values = {}
    for src in result["ids"].values():
        for k, v in src.items():
            values.setdefault(k, set()).add(v)
    return {k: next(iter(v)) for k, v in values.items() if len(v) == 1}


def classify(local, rows, ids):
    """录音命中独立于发行确定；仅在存在独立发行依据时允许发行字段。"""
    from .identifiers import extract

    ranked = rescore.rank(local, rows)
    matches = [
        r
        for r in ranked
        if extract({"recording": r["id"]})
        and rescore.aligned(local, r)
        and r["points"]["时长"]
        and r.get("similarity", 1) >= 0.9
        and (not ids.get("recording") or ids["recording"] == r["id"])
    ]
    recordings = {r["id"] for r in matches}
    releases = {
        r["release"]
        for r in matches
        if extract({"releaseId": r.get("release")})
        and (not ids.get("releaseId") or ids["releaseId"] == r["release"])
    }
    for row in ranked:
        if row not in matches:
            row["rejected"] = "录音证据不足或冲突"
        elif len(recordings) != 1:
            row["rejected"] = "录音歧义"
        elif (
            not row.get("release")
            or row["release"] not in releases
            or len(releases) != 1
            or not (
                ids.get("releaseId")
                or (
                    row["points"]["专辑"]
                    and (
                        local.get("year")
                        and row.get("year")
                        or local.get("track")
                        and row.get("track")
                    )
                )
            )
        ):
            row["rejected"] = "发行版本歧义或缺少独立佐证"
    return ranked


class Trials:
    """复用资料库互斥锁、SQLite 事务、来源开关和限流。"""

    def __init__(self, online):
        self.online = online
        self.lib = online.library
        self.db = self.lib.db
        self.client = acoustid.Client(self.lib)
        self.job = None
        self.current = None
        self.uses_ac = False

    async def execute(self, cmd):
        """回放只读本地快照，采集和恢复必须显式触发。"""
        if cmd.action in (
            "status",
            "check",
            "link",
            "enable",
            "disable",
            "disconnect",
            "save",
        ):
            state = await self.client.configure(cmd)
            if (
                self.uses_ac
                and self.job
                and not self.job.done()
                and cmd.action != "status"
                and (cmd.action != "check" or not state["enabled"])
            ):
                self.job.cancel()
                await asyncio.gather(self.job, return_exceptions=True)
                await self.lib.sql(
                    "UPDATE trials SET state='授权失效' WHERE id=? AND state!='完成'",
                    self.current,
                )
            return state
        async with self.lib.control:
            if self.lib.restoring:
                raise Failure(409, "busy")
            if cmd.action == "cancel":
                await self.db(validation.job, cmd)
                if self.current != cmd.trial or not self.job or self.job.done():
                    raise Failure(409, "busy")
                self.job.cancel()
                await asyncio.gather(self.job, return_exceptions=True)
                await self._state(cmd, "已取消")
                return {"state": "已取消"}
            if cmd.action not in ("start", "resume"):
                return await self.db(validation.command, cmd)
            if self.job and not self.job.done():
                raise Failure(409, "busy")
            state = self.client.status()
            row = await self.db(validation.job, cmd)
            fp = (
                cmd.fingerprint
                if cmd.action == "start"
                else json.loads(row["options"]).get("fingerprint")
            )
            if fp:
                if not state["enabled"]:
                    raise Failure(409, "source_disabled")
                if not state["tool"]:
                    raise Failure(409, "fpcalc_missing")
                fingerprint.account(self.lib.rt, cmd.scope)
            opt = await self.db(
                _transition, cmd, state["version"] if state["enabled"] else ""
            )
            self.current = cmd.trial
            self.uses_ac = bool(opt["fingerprint"] or opt["ids"] and opt["version"])
            self.job = self.lib.trial_job = asyncio.create_task(self._run(cmd, opt))
            return {"state": "运行中"}

    async def _state(self, cmd, state):
        await self.lib.sql("UPDATE trials SET state=? WHERE id=?", state, cmd.trial)

    async def _save(self, cmd, sample, result, prior, started):
        metrics = result["metrics"]
        metrics["ms"] = round(1000 * (time.monotonic() - started))
        for k, v in prior.items():
            if k in ("ms", "bytes", "attempts", "generated"):
                metrics[k] = metrics.get(k, 0) + v
            else:
                metrics[k] = max(metrics.get(k, 0), v)
        await self.lib.sql(
            "UPDATE trial_items SET result=? WHERE trial=? AND track=?",
            json.dumps(result),
            cmd.trial,
            sample["track"],
        )

    async def _run(self, cmd, opt):
        state = "中断"
        try:
            while row := await self.db(_next, cmd.trial, cmd.scope):
                sample, valid, prior = row
                result = {
                    "status": "文件身份已变化",
                    "metrics": {},
                    "ids": sample["ids"],
                }
                started = time.monotonic()
                if valid:
                    try:
                        if opt["albums"] and sample["album"]:
                            await self._albums(cmd, sample, opt)
                        await self._identify(cmd, opt, sample, result)
                    except Failure as exc:
                        if exc.code in (
                            "source_rate",
                            "source_cooling",
                            "source_unavailable",
                            "source_credentials",
                            "source_disabled",
                        ):
                            state = (
                                "授权失效"
                                if exc.code in ("source_credentials", "source_disabled")
                                else "退避"
                            )
                            result.update(status=exc.code, pending=True)
                            await self._save(cmd, sample, result, prior, started)
                            return
                        result["status"] = exc.code
                    except asyncio.CancelledError:
                        result.update(status="中断", pending=True)
                        await self._save(cmd, sample, result, prior, started)
                        raise
                    except (httpx.HTTPError, TimeoutError):
                        result["status"] = "超时或读取失败"
                    except (ValueError, KeyError, TypeError, AttributeError, OSError):
                        result["status"] = "无效音频或响应异常"
                await self._save(cmd, sample, result, prior, started)
            state = "完成"
        except asyncio.CancelledError:
            state = "中断"
        except (
            Failure,
            sqlite3.Error,
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ):
            state = "中断"
        finally:
            await self._state(cmd, state)

    async def _albums(self, cmd, sample, opt):
        group = sample["album"]
        row = await self.db(_album, cmd.trial, group)
        if not row or row[1]:
            return
        album = sample["local"].get("album", "")
        if (
            len(json.loads(row[0])) < 2
            or not album
            or len(album) > 128
            or re.search(
                r"(?i)[\\:/?=&\x00-\x1f]|token|cookie|password|authorization", album
            )
        ):
            return
        record = {"items": [], "log": []}
        for src in sorted(
            {"netease", "qq"} & set(opt["sources"]) & await self.db(_sources)
        ):
            try:
                found = await self.online._read(cmd, src, {"albumSearch": album})
                exact = sorted(
                    {
                        r["id"]
                        for r in found
                        if album_match.norm("album", r["title"])
                        == album_match.norm("album", album)
                    }
                )
                record["log"].append(
                    dict(
                        source=src,
                        status="版本歧义"
                        if len(exact) > 2
                        else "检索命中"
                        if exact
                        else "查询无结果",
                        count=len(exact),
                    )
                )
                if len(exact) > 2:
                    continue
                for release in exact:
                    items = await self.online._read(
                        cmd,
                        src,
                        {"albumLookup": release, "positions": True, "art": False},
                    )
                    if items and items[0]["id"] == release:
                        record["items"].append(items)
                    else:
                        record["log"].append(dict(source=src, status="缺少元数据"))
            except Failure as exc:
                record["log"].append(
                    dict(source=src, status="来源故障", error=exc.code)
                )
        await self.lib.sql(
            "UPDATE trial_albums SET result=? WHERE trial=? AND album=?",
            json.dumps(record),
            cmd.trial,
            group,
        )

    async def _identify(self, cmd, opt, sample, result):
        metrics = result["metrics"]
        result["status"] = "未查询"
        if not (opt["ids"] or opt["fingerprint"]):
            return
        sources = await self.db(_sources)
        sources.intersection_update(opt.get("sources", sources))
        key = digest(
            cmd.scope,
            sample["identity"],
            sample["local"],
            sample["ids"],
            opt["ids"],
            opt["fingerprint"],
            opt["seconds"],
            opt["mib"],
            "mb" in sources,
            bool(opt["version"]),
        )
        cached = await self.db(_cache, key) if sample["identity"] else None
        if cached:
            result.update(cached, metrics={"cache": 1})
            return

        async def resolve_ids():
            ids = _ids(result)
            if not ids:
                return False
            rows = []
            if "mb" in sources and set(ids) - {"acoustid"}:
                rows.extend(await self.online._read(cmd, "mb", ids))
            if ids.get("acoustid") and opt["version"]:
                _, more = await self.client.lookup(
                    opt["version"], trackid=ids["acoustid"]
                )
                rows.extend(more)
            if not (
                "mb" in sources
                and set(ids) - {"acoustid"}
                or ids.get("acoustid")
                and opt["version"]
            ):
                return False
            ranked = classify(sample["local"], rows, ids)
            result["byId"] = [dict(r, via="id") for r in ranked]
            metrics["identifiers"] = 1
            result["status"] = "标识命中" if ranked else "标识无结果"
            return any(
                not r.get("rejected") or r["rejected"].startswith("发行")
                for r in ranked
            )

        sufficient = opt["ids"] and await resolve_ids()
        if opt["fingerprint"] and not sufficient:
            if await self.db(health.read, "acoustid"):
                raise Failure(429, "source_cooling")
            query = await fingerprint.read(
                self.lib.rt, cmd.scope, sample, opt, result, resolve_ids
            )
            if query:
                metrics["queries"] = 1
                hit, rows = await self.client.lookup(opt["version"], **query)
                ranked = classify(sample["local"], rows, _ids(result))
                result["byPrint"] = [dict(r, via="print") for r in ranked]
                metrics.update(
                    hits=int(hit),
                    metadata=int(any(r.get("artist") and r.get("id") for r in ranked)),
                    release=int(any(not r.get("rejected") for r in ranked)),
                )
                result["status"] = (
                    "查询无结果"
                    if not hit
                    else "缺少元数据"
                    if not metrics["metadata"]
                    else "发行确定"
                    if metrics["release"]
                    else "版本歧义或证据不足"
                )
        if sample["identity"] and result["status"] != "未查询":
            await self.db(
                _cache, key, {k: v for k, v in result.items() if k != "metrics"}
            )
