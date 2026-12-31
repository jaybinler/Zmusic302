"""每次解析使用独立 HTTP 会话，不保存账号 Cookie 和临时地址。"""

import asyncio
import ipaddress
import json
import re
import socket
import sqlite3
from contextlib import closing
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from p115cipher import rsa_decrypt, rsa_encrypt

from . import write_guard
from .cdn import approved, valid_host
from .settings import Failure
from .sign_guard import Refused, sign_request
from .storage import digest
from .trace import timed

SIGN_URL = "https://proapi.115.com/app/chrome/downurl"


class _RetrySign(Exception):
    """仅用于明确的临时签发错误，退出响应上下文后再尝试一次。"""


async def _json(client, method, url, **kwargs):
    async def send(first):
        return await _request_json(client, method, url, first, **kwargs)

    if write_guard.current():
        return await write_guard.request(send, method, url)
    if url != SIGN_URL:
        return await send(True)
    try:
        return await sign_request(send, True)
    except _RetrySign:
        await asyncio.sleep(0.25)
        return await sign_request(send, False)


async def _request_json(client, method, url, first, **kwargs):
    async with client.stream(method, url, **kwargs) as response:
        if write_guard.current():
            write_guard.response_status(response, method, url, first)
        if url == SIGN_URL and response.status_code == 405:
            raise Refused(response.headers)
        if url == SIGN_URL and response.status_code in (502, 503, 504):
            if first and "retry-after" not in response.headers:
                raise _RetrySign
            raise Failure(502, "provider_response")
        if response.status_code in (401, 403) and url.endswith(
            "/api/115/openapi-cookie"
        ):
            raise Failure(503, "token_rejected")
        if response.status_code in (401, 403, 503):
            raise Failure(503, "authorization_unavailable")
        if response.status_code != 200:
            raise Failure(502, "provider_response")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > 4_194_304:
                raise Failure(502, "provider_limit")
        data = json.loads(body)
    if not isinstance(data, dict):
        raise Failure(502, "provider_format")
    return data


@timed("auth")
async def _authorize(client, source):
    try:
        token = Path(source.token_file).read_text("utf-8-sig").strip()
    except OSError:
        raise Failure(503, "token_unavailable") from None
    if not token or not re.fullmatch(r"[\x21-\x7e]+", token):
        raise Failure(503, "invalid_token_file")
    obj = await _json(
        client,
        "POST",
        source.base_url + "/api/115/openapi-cookie",
        headers={"Authorization": "Bearer " + token},
        json={},
    )
    for key in source.cookie_field.split("."):
        obj = obj.get(key) if isinstance(obj, dict) else None
    if not isinstance(obj, str) or not re.fullmatch(r"[\x20-\x7e]+", obj):
        raise Failure(503, "cookie_field")
    jar = SimpleCookie(obj)
    if not all(k in jar and jar[k].value for k in ("UID", "CID", "SEID")):
        raise Failure(503, "cookie_format")
    uid = jar["UID"].value.split("_")[0]
    if not uid.isdecimal():
        raise Failure(503, "cookie_uid")
    return obj, int(uid)


@timed("find")
async def _find(client, parent, name, file):
    offset, total, match = 0, None, None
    matches = {}
    for _ in range(40):
        page = await _json(
            client,
            "GET",
            "https://webapi.115.com/files",
            params={
                "cid": parent,
                "offset": offset,
                "limit": 500,
                "show_dir": 1,
                "cur": 1,
                "o": "file_name",
                "asc": 1,
                "record_open_time": 0,
            },
        )
        if not page.get("state"):
            if any(str(page.get(k)) == "990001" for k in ("errno", "errNo")):
                raise Failure(503, "session_expired")
            raise Failure(502, "list_failed")
        current = page.get("cid")
        if current is None:
            current = page["path"][-1]["cid"]
        if int(current) != parent or int(page["offset"]) != offset:
            raise Failure(409, "directory_changed")
        count = int(page["count"])
        if total is not None and total != count:
            raise Failure(409, "directory_changed")
        total = count
        rows = page["data"]
        for row in rows:
            if isinstance(name, set):
                key = row["n"].casefold()
                if key not in name or "fid" not in row:
                    continue
                if int(row["cid"]) != parent or key in matches:
                    raise Failure(409, "ambiguous")
                matches[key] = row
                continue
            if row["n"].casefold() != name.casefold():
                continue
            if ("fid" in row) != file:
                raise Failure(409, "ambiguous")
            if match is not None:
                raise Failure(409, "ambiguous")
            if int(row["cid" if file else "pid"]) != parent:
                raise Failure(409, "wrong_parent")
            match = row
        offset += len(rows)
        if offset == total:
            if isinstance(name, set):
                return list(matches.values())
            if match is None:
                raise Failure(404, "not_found")
            return match
        if not rows or offset > total:
            break
    raise Failure(502, "incomplete_directory")


@timed("sign")
async def _sign(client, row, size, uid):
    if str(row.get("s")) != str(size) or not row.get("pc"):
        raise Failure(409, "file_mismatch")
    payload = json.dumps({"pickcode": row["pc"], "user_id": uid}).encode()
    resp = await _json(
        client,
        "POST",
        SIGN_URL,
        data={"data": rsa_encrypt(payload).decode("ascii")},
    )
    if not resp.get("state") or not resp.get("data"):
        raise Failure(502, "sign_failed")
    try:
        records = json.loads(rsa_decrypt(resp["data"]))
    except (TypeError, ValueError, IndexError, OverflowError):
        raise Failure(502, "sign_decode_failed") from None
    if not isinstance(records, dict):
        raise Failure(502, "sign_decode_failed")
    entry = records.get(str(row["fid"]))
    if (
        len(records) != 1
        or not isinstance(entry, dict)
        or not isinstance(entry.get("file_name"), str)
        or entry["file_name"].casefold() != row["n"].casefold()
        or str(entry.get("file_size")) != str(size)
        or entry.get("pick_code") != row["pc"]
    ):
        raise Failure(409, "signed_file_mismatch")
    link = entry.get("url")
    if not isinstance(link, dict) or not link.get("url"):
        raise Failure(502, "sign_failed")
    return link["url"]


async def _locate(drive, path, size, store, namespace, ttl, fresh, trace=None):
    parent = 0
    for depth, name in enumerate(path[:-1], 1):
        prefix = path[:depth]
        key = digest(namespace, "dir", prefix, parent)
        cached = store.get(key) if store and ttl and not fresh else None
        if trace is not None and store and ttl and not fresh:
            trace["dirQueries"] = trace.get("dirQueries", 0) + 1
            trace["dirHits"] = trace.get("dirHits", 0) + int(bool(cached))
        if cached:
            parent = int(cached["fid"])
            continue
        parent = int((await _find(drive, parent, name, False))["cid"])
        if parent <= 0:
            raise Failure(409, "invalid_directory")
        if store and ttl:
            store.put(key, "dir", prefix, 0, parent, None, ttl)
    return await _find(drive, parent, path[-1], True)


def _registered_size(store, path, size, uid, row):
    # 极音乐重新扫描前可能仍返回旧大小。只认本账号已验证切换的精确对象。
    if not getattr(store, "path", None):
        return size
    journal = store.path.with_name("originals.db")
    try:
        if journal.is_symlink() or not journal.is_file():
            return size
        with closing(
            sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=0.2)
        ) as db:
            db.create_collation(
                "MUSIC_NAME",
                lambda a, b: (
                    (a.casefold() > b.casefold()) - (a.casefold() < b.casefold())
                ),
            )
            for index in range(1, len(path)):
                rel = "/".join(path[index:])
                rows = db.execute(
                    "SELECT state FROM originals WHERE relative=? COLLATE MUSIC_NAME LIMIT 2",
                    (rel,),
                ).fetchall()
                if len(rows) != 1:
                    continue
                state = json.loads(rows[0][0])
                remote = state["cloud"]
                audio = remote["audio"]
                if (
                    not state.get("switching")
                    and size in state.get("previousSizes", [])
                    and remote["account"] == digest(uid)
                    and remote["root"].casefold()
                    == ("/" + "/".join(path[:index])).casefold()
                    and audio
                    and state["synced"]["audio"] == audio["sha"] == row["sha"].lower()
                    and audio["id"] == str(row["fid"])
                    and audio["pc"] == row["pc"]
                    and audio["parent"] == int(row["cid"])
                    and audio["size"] == int(row["s"])
                ):
                    return audio["size"]
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        return size
    return size


async def _sign_located(drive, store, path, row, size, uid):
    if str(row.get("s")) != str(size):
        size = await asyncio.to_thread(_registered_size, store, path, size, uid, row)
    return await _sign(drive, row, size, uid)


async def _cached_sign(drive, cfg, path, size, uid, store, details, locks):
    ns = digest(
        uid,
        cfg.tgtodrive.base_url,
        cfg.cache.model_dump(),
        [m.model_dump() for m in cfg.mappings],
    )
    key = digest(ns, path, size)
    # Striped locks bound memory and coalesce cold lookups for an identical file.
    async with locks[int(key[:4], 16) % len(locks)]:
        cached = store.get(key)
        details["hit"] = int(bool(cached))
        if cached:
            row = {"fid": cached["fid"], "pc": cached["pc"], "n": path[-1], "s": size}
            try:
                return await _sign(drive, row, size, uid)
            except Failure as exc:
                if exc.code not in ("sign_failed", "signed_file_mismatch"):
                    raise
                store.clear(key)
                details["hit"] = 0
        ttl = cfg.cache.directory_ttl_seconds
        try:
            row = await _locate(
                drive, path, size, store, ns, ttl, bool(cached), details.get("trace")
            )
        except Failure as exc:
            if cached or not ttl or exc.code not in ("directory_changed", "not_found"):
                raise
            row = await _locate(drive, path, size, store, ns, ttl, True)
        url = await _sign_located(drive, store, path, row, size, uid)
        if str(row["s"]) != str(size):
            return url
        store.put(
            key,
            "file",
            path,
            size,
            row["fid"],
            row["pc"],
            cfg.cache.file_id_ttl_seconds,
        )
        return url


async def resolve(
    config, path, size, ua, transport=None, *, store=None, details=None, locks=None
):
    """用本轮授权按目录定位唯一文件，再申请原始客户端的临时地址。"""
    opts = {
        "timeout": config.server.timeout_seconds,
        "trust_env": False,
        "follow_redirects": False,
        "transport": transport,
    }
    if details is not None:
        trace = details.setdefault("trace", {})

        async def record_status(response):
            path = response.request.url.path
            stage = (
                "sign"
                if path == "/app/chrome/downurl"
                else ("find" if path == "/files" else "auth")
            )
            statuses = trace.setdefault("providerStatus", {})
            if stage == "sign" and statuses.get(stage) in (405, 502, 503, 504):
                trace["signRetry"] = statuses[stage]
            statuses[stage] = response.status_code

        opts["event_hooks"] = {"response": [record_status]}
    async with httpx.AsyncClient(**opts) as auth:
        cookie, uid = await _authorize(auth, config.tgtodrive)
    async with httpx.AsyncClient(
        headers={"Cookie": cookie, "User-Agent": ua}, **opts
    ) as drive:
        if store and config.cache.file_id_ttl_seconds:
            try:
                return await _cached_sign(
                    drive, config, path, size, uid, store, details, locks
                )
            except sqlite3.Error:
                raise Failure(503, "cache_error") from None
        row = await _locate(drive, path, size, None, None, 0, True)
        return await _sign_located(drive, store, path, row, size, uid)


def hostname(url):
    """仅解析 HTTPS 主机，不记录签名或跟随跳转。"""
    if (
        not isinstance(url, str)
        or not re.fullmatch(r"[\x21-\x7e]+", url)
        or "\\" in url
    ):
        raise Failure(502, "invalid_url")
    u = urlsplit(url)
    if (
        u.scheme != "https"
        or not u.hostname
        or u.port not in (None, 443)
        or u.username is not None
        or u.fragment
        or not valid_host(u.hostname)
    ):
        raise Failure(502, "invalid_target")
    return u.hostname


def discover(url, cfg, store, source, record=None):
    """所有签发入口只登记未批准的合法主机，不授予访问权限。"""
    host = hostname(url)
    if not approved(host, cfg.playback.cdn_hosts):
        if record is not None:
            record.setdefault("hosts", {})[source] = host
        if hasattr(store, "discover"):
            try:
                store.discover(host, source)
            except sqlite3.Error:
                pass
    return host


@timed("cdn")
async def validate(url, hosts):
    """校验授权规则，并拒绝解析到非公网地址的目标。"""
    host = hostname(url)
    if not approved(host, hosts):
        raise Failure(502, "unapproved_host")
    records = await asyncio.get_running_loop().getaddrinfo(
        host, 443, type=socket.SOCK_STREAM
    )
    if not records:
        raise Failure(502, "dns_empty")
    for record in records:
        ip = ipaddress.ip_address(record[4][0])
        if not ip.is_global or ip.is_multicast:
            raise Failure(502, "non_public_target")
