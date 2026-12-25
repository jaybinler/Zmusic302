"""独立的 AcoustID 授权和只读查询客户端。"""

import asyncio
import json
import math
import re
import time
from datetime import datetime, timezone

import httpx

from . import health, identifiers
from .credentials import Vault
from .runtime import _replace
from .settings import Failure

ORIGIN = "https://api.acoustid.org/v2/"
META = "recordings releasegroups releases tracks isrcs"


def _auth_error(method, status, code):
    """仅使用官方错误码分类，不把服务端响应正文和密钥转交浏览器。"""
    if str(code) in ("4", "17"):
        return Failure(403, "acoustid_app_invalid")
    if str(code) in ("6", "21") and method != "user/request_link":
        return Failure(
            403,
            "acoustid_user_invalid" if str(code) == "6" else "acoustid_user_required",
        )
    if str(code) == "14":
        return Failure(429, "source_rate")
    if str(code) in ("5", "13"):
        return Failure(502, "source_unavailable")
    if method == "user/request_link":
        return Failure(403, "acoustid_link_denied")
    if status in (401, 403) or str(code) == "12":
        return Failure(403, "acoustid_auth_denied")
    return Failure(502, "acoustid_response")


def _names(items):
    return " / ".join(a["name"] for a in items or [] if a.get("name"))


def candidates(results):
    """保留录音与具体发行的层次；不从发行组推导碟轨。"""
    rows = []
    for hit in results[:10]:
        for rec in hit.get("recordings") or []:
            if not rec.get("title") or not identifiers.extract(
                {"recording": rec.get("id")}
            ):
                continue
            score = float(hit.get("score", 1))
            if not 0 <= score <= 1:
                continue
            base = dict(
                id=rec["id"],
                source="acoustid",
                title=rec["title"],
                artist=_names(rec.get("artists")),
                duration=rec.get("duration"),
                acoustid=hit.get("id"),
                similarity=score,
                isrcs=[
                    s for s in rec.get("isrcs", []) if identifiers.extract({"isrc": s})
                ],
            )
            groups = rec.get("releasegroups") or []
            editions = [(g, r) for g in groups for r in g.get("releases") or []]
            editions.extend(({}, r) for r in rec.get("releases") or [])
            for g, r in editions or [(g, {}) for g in groups] or [({}, {})]:
                date = r.get("date") or {}
                year = date.get("year") if isinstance(date, dict) else str(date)[:4]
                for medium in r.get("mediums") or r.get("media") or [{}]:
                    for track in medium.get("tracks") or [{}]:
                        row = dict(
                            base,
                            releaseGroup=g.get("id"),
                            groupTitle=g.get("title"),
                            release=r.get("id"),
                            album=r.get("title"),
                            albumArtist=_names(r.get("artists")),
                            year=year,
                            discNumber=medium.get("position"),
                            track=track.get("position"),
                        )
                        clean = {
                            k: str(v)[:512]
                            for k, v in row.items()
                            if v
                            and isinstance(v, (str, int, float))
                            and "://" not in str(v)
                        }
                        clean.update(similarity=base["similarity"], isrcs=base["isrcs"])
                        rows.append(clean)
                        if len(rows) >= 100:
                            return rows
    return rows


class Client:
    """按实例串行查询，授权版本变化后拒绝继续使用旧凭据。"""

    def __init__(self, library):
        self.db = library.db
        folder = library.rt.store.path.parent
        self.vault = Vault(folder)
        self.vault.key = folder / "acoustid.key"
        self.vault.file = folder / "acoustid.enc"
        self.lock = asyncio.Lock()
        self.last = 0
        self.active = None

    def status(self):
        """仅返回密文版本、启用状态及工具可用性。"""
        import shutil

        status = self.vault.status(ORIGIN)
        enabled = False
        if status["state"] == "ready":
            _, data = self.vault.read(ORIGIN, status["version"])
            enabled = data["enabled"]
        return dict(status, enabled=enabled, tool=bool(shutil.which("fpcalc")))

    async def _approval(self, app, user):
        reply = await self.request("user/link_status", app, user, {})
        key = reply.get("key")
        status = key.get("state") if isinstance(key, dict) else None
        if status == "denied":
            status = "declined"
        if status not in (
            "approved",
            "pending",
            "expired",
            "unknown",
            "declined",
            "revoked",
        ):
            raise Failure(502, "acoustid_response")
        return status

    async def configure(self, cmd):
        """保存、撤销、关联或检查密钥，浏览器仅接收短码。"""
        state = self.status()
        if cmd.action == "status":
            return state
        if cmd.version != state["version"]:
            raise Failure(409, "account_changed")
        extra = {}
        if cmd.action == "disconnect":
            pair = None
        elif cmd.action in ("link", "save", "save_check"):
            app = cmd.app_key.strip()
            user = cmd.user_key.strip()
            if not app:
                raise Failure(400, "acoustid_app_invalid")
            if cmd.action == "link":
                result = await self.request(
                    "user/request_link", app, "", {"device": "ZMusic302 NAS"}
                )
                try:
                    user = result["user"]["apikey"]
                    info = result["user"]["link"]
                    if not re.fullmatch("[A-Za-z0-9-]{4,32}", info["code"]):
                        raise ValueError
                    expires = datetime.fromisoformat(info["expires"])
                    if expires.tzinfo is None:
                        expires = expires.replace(tzinfo=timezone.utc)
                    if expires <= datetime.now(timezone.utc):
                        raise Failure(409, "acoustid_expired")
                    extra = dict(
                        code=info["code"],
                        expires=expires.isoformat(),
                        approval="pending",
                    )
                except (TypeError, ValueError, KeyError):
                    raise Failure(502, "acoustid_response") from None
            if not isinstance(user, str) or not re.fullmatch(r"[!-~]{1,256}", user):
                raise Failure(400, "acoustid_user_invalid")
            if cmd.action == "save_check":
                if app == user:
                    raise Failure(400, "acoustid_same_keys")
                status = await self._approval(app, user)
                if status != "approved":
                    raise Failure(403, "acoustid_" + status)
                extra["approval"] = status
            pair = (app, dict(user=user, enabled=False))
        else:
            app, data = self.vault.read(ORIGIN, cmd.version)
            if cmd.action in ("check", "enable"):
                status = await self._approval(app, data["user"])
                if cmd.version != self.status()["version"]:
                    raise Failure(409, "account_changed")
                extra["approval"] = status
                if cmd.action == "check" and (
                    status == "approved" or not data["enabled"]
                ):
                    return dict(state, **extra)
                data["enabled"] = status == "approved"
            else:
                data["enabled"] = False
            pair = (app, data)
        self.vault.change(ORIGIN, cmd.version, pair, _replace)
        if self.active:
            self.active.cancel()
        return dict(self.status(), **extra)

    async def lookup(self, version, **query):
        """指纹只进入 HTTPS 表单，禁止上传原音频和投稿。"""
        app, data = self.vault.read(ORIGIN, version)
        if not data["enabled"]:
            raise Failure(409, "source_disabled")
        reply = await self.request(
            "lookup", app, data["user"], dict(query, meta=META), version
        )
        results = reply.get("results", [])
        if "fingerprint" in query:
            for hit in results:
                hit.setdefault("score", 0)
        return bool(results), candidates(results)

    async def request(self, method, app, user, params, version=None):
        """统一限速、响应上限和持久化退避。"""
        if method not in ("lookup", "user/link_status", "user/request_link"):
            raise Failure(400, "invalid_input")
        async with self.lock:
            remaining = await self.db(health.read, "acoustid")
            if remaining:
                failure = Failure(
                    429, "source_cooling" if method == "lookup" else "acoustid_cooling"
                )
                failure.retry_after = math.ceil(remaining)
                raise failure
            await asyncio.sleep(max(0, self.last + 1.05 - time.monotonic()))
            if version and version != self.status()["version"]:
                raise Failure(409, "source_disabled")
            self.last = time.monotonic()
            self.active = asyncio.current_task() if version else None
            try:
                async with asyncio.timeout(18):
                    return await self._send(method, app, user, params)
            except (
                TimeoutError,
                httpx.HTTPError,
                ValueError,
                TypeError,
                AttributeError,
                Failure,
            ) as err:
                if isinstance(err, Failure):
                    failure = err
                elif isinstance(err, (TimeoutError, httpx.TimeoutException)):
                    failure = Failure(504, "acoustid_timeout")
                elif isinstance(err, httpx.HTTPError):
                    failure = Failure(502, "acoustid_network")
                else:
                    failure = Failure(502, "acoustid_response")
                if failure.code in (
                    "source_rate",
                    "source_unavailable",
                    "acoustid_timeout",
                    "acoustid_network",
                ):
                    seconds = max(60, getattr(failure, "retry_after", 0))
                    await self.db(health.record, "acoustid", seconds, failure.code)
                    failure.retry_after = seconds + 1
                # 既有指纹任务依赖通用分类来暂停队列；仅配置接口细分提示。
                if method == "lookup":
                    if failure.code in (
                        "acoustid_app_invalid",
                        "acoustid_user_invalid",
                        "acoustid_user_required",
                        "acoustid_auth_denied",
                    ):
                        raise Failure(403, "source_credentials") from None
                    if failure.code.startswith("acoustid_"):
                        raise Failure(502, "source_unavailable") from None
                elif failure.code in ("source_rate", "source_unavailable"):
                    failure.code = (
                        "acoustid_rate"
                        if failure.code == "source_rate"
                        else "acoustid_unavailable"
                    )
                raise failure from None
            finally:
                self.active = None

    async def _send(self, method, app, user, params):
        headers = {"Acoustid-App-Key": app, "Accept-Encoding": "identity"}
        if user:
            headers["Acoustid-User-Key"] = user
        async with httpx.AsyncClient(
            trust_env=False, headers=headers, timeout=12
        ) as client:
            request = (
                client.stream("POST", ORIGIN + method, data=params)
                if method == "lookup"
                else client.stream("GET", ORIGIN + method, params=params)
            )
            async with request as r:
                if r.status_code in (429, 503):
                    error = Failure(
                        503,
                        "source_rate" if r.status_code == 429 else "source_unavailable",
                    )
                    error.retry_after = health.retry_after(
                        r.headers.get("retry-after", "")
                    )
                    raise error
                if r.status_code >= 500:
                    raise Failure(502, "source_unavailable")
                body = bytearray()
                async for block in r.aiter_bytes(16384):
                    body.extend(block)
                    if len(body) > 4 * 1024**2:
                        raise Failure(502, "body_limit")
                try:
                    result = json.loads(body)
                except ValueError:
                    result = None
                if (
                    isinstance(result, dict)
                    and result.get("status") == "ok"
                    and r.status_code == 200
                ):
                    return result
                error = result.get("error") if isinstance(result, dict) else None
                code = error.get("code") if isinstance(error, dict) else None
                if code is None and r.status_code not in (401, 403):
                    raise Failure(502, "acoustid_response")
                failure = _auth_error(method, r.status_code, code)
                if failure.code == "source_rate":
                    failure.retry_after = health.retry_after(
                        r.headers.get("retry-after", "")
                    )
                raise failure
