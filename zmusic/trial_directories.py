"""仅在用户授权后补齐验证任务的目录证据，无音频或外部曲库请求。"""

import asyncio
import json

import httpx

from . import batch_store, enrichment, fingerprint, validation
from . import directory_evidence as paths
from .library import _identity, _request, _sid
from .settings import Failure
from .storage import digest


def _prepare(db, cmd):
    if not cmd.consent:
        raise Failure(403, "invalid_input")
    if validation.job(db, cmd)["state"] != "完成":
        raise Failure(409, "busy")
    entries = {}
    # 只核对本任务涉及的目录，数据库查询不携带路径。
    folders = {}
    for key, aid, n in db.execute(
        """SELECT d.folder,json_extract(t.summary,'$.albumId'),count(*) FROM track_dirs d
        JOIN tracks t ON t.id=d.track WHERE t.scope=? AND t.review=0 AND d.folder IN
        (SELECT f.folder FROM trial_items i JOIN track_dirs f ON i.track=f.track WHERE i.trial=?)
        GROUP BY d.folder,json_extract(t.summary,'$.albumId')""",
        (cmd.scope, cmd.trial),
    ):
        folders.setdefault(key, {})[aid] = n
    for tid, raw, saved, identity, sid, review, folder, label in db.execute(
        """SELECT i.track,i.sample,i.result,t.identity,t.sid,t.review,d.folder,d.label
        FROM trial_items i JOIN tracks t ON t.id=i.track
        LEFT JOIN track_dirs d ON d.track=t.id WHERE i.trial=? AND t.scope=?""",
        (cmd.trial, cmd.scope),
    ):
        s = json.loads(raw)
        r = json.loads(saved or "{}")
        if (
            not saved
            or r.get("status") == "未选中"
            or r.get("pending")
            or r.get("directory", {}).get("root")
        ):
            continue
        token = digest(raw, saved, identity, review)
        if (
            review
            or not identity
            or identity != s.get("identity")
            or sid != s.get("sid")
            or s["track"] != tid
        ):
            entries[tid] = (token, {"error": "文件身份变化"}, None)
            continue
        snap = enrichment.snapshot(db, cmd.scope, sid)
        local = s["local"]
        protected = (
            set(snap["locked"])
            | set(snap["local"]["manual"])
            | set(batch_store.ignored_fields(db, tid, snap["version"]))
        )
        if any(
            local.get(k) != snap["local"].get(k)
            for k in (
                "title",
                "artist",
                "album",
                "duration",
                "track",
                "year",
                "discNumber",
            )
        ):
            entries[tid] = (token, {"error": "样本标签已变化"}, None)
            continue
        info = {
            "blocked": sorted(
                k for k in s["targets"] if k in protected or snap["local"].get(k)
            )
        }
        if folder and label and paths._name(label):
            for field in ("album", "artist"):
                if local.get(field) and paths.key(field, label) == paths.key(
                    field, local[field]
                ):
                    members = folders.get(folder, {})
                    info.update(
                        folder=folder,
                        indexField=field,
                        indexLabel=label,
                        neighbors=sum(members.values()),
                        albumGroups=sum(bool(a) for a in members),
                    )
                    if (
                        field == "album"
                        and local.get("albumId")
                        and any(a and a != local["albumId"] for a in members)
                    ):
                        info["mixed"] = True
                    break
        info["anchor"] = all(
            local.get(k)
            and snap["raw"].get(k) == local[k]
            and snap["detail"].get(k) == local[k]
            and k not in snap["origins"]
            for k in ("artist", "album")
        )
        entries[tid] = (digest(token, snap["version"], info), info, s)
    return entries


def _finish(db, cmd, entries):
    before = _prepare(db, cmd)
    if {k: v[0] for k, v in before.items()} != {k: v[0] for k, v in entries.items()}:
        raise Failure(409, "selection_changed")
    for tid, (_, info, _) in entries.items():
        db.execute(
            """UPDATE trial_items SET result=json_set(result,'$.directory',json(?))
                   WHERE trial=? AND track=?""",
            (json.dumps(info), cmd.trial, tid),
        )
    return validation.command(db, cmd.model_copy(update={"action": "view"}))


async def capture(app, cmd):
    """复核账号、身份和任务版本。网络等待期间释放资料库锁。"""
    async with app.lib.control:
        if app.lib.restoring:
            raise Failure(409, "busy")
        entries = await app.db(_prepare, cmd)
    pending = [(info, s) for _, info, s in entries.values() if s]
    if pending and cmd.lookup:
        rt = app.lib.rt
        cfg = rt.cfg
        auth = fingerprint.account(rt, cmd.scope)
        slots = asyncio.Semaphore(3)

        async def one(client, info, s):
            try:
                async with slots:
                    if cfg is not rt.cfg:
                        raise Failure(409, "selection_changed")
                    data = await _request(client, auth, "getSong", id=s["sid"])
                    song = data["song"]
                    if (
                        not isinstance(song, dict)
                        or _sid(song) != s["sid"]
                        or _identity(song) != s["identity"]
                    ):
                        info.clear()
                        info["error"] = "文件身份变化"
                        return
                    info.update(paths.mapped(cfg, song["path"], s["local"], cmd.scope))
            except Failure as exc:
                info["error"] = (
                    "映射未匹配"
                    if exc.code in ("unmapped", "invalid_path")
                    else "详情不可用"
                )
            except (
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
                httpx.HTTPError,
                TimeoutError,
            ):
                info["error"] = "详情查询失败"

        async with httpx.AsyncClient(
            base_url=cfg.server.upstream, trust_env=False, timeout=6
        ) as client:
            try:
                async with asyncio.timeout(45):
                    await asyncio.gather(*(one(client, info, s) for info, s in pending))
            except TimeoutError:
                for info, _ in pending:
                    if "root" not in info:
                        info.setdefault("error", "详情查询超时")
        if cfg is not rt.cfg:
            raise Failure(409, "selection_changed")
        fingerprint.account(rt, cmd.scope)
    elif pending:
        for info, _ in pending:
            info["error"] = (
                "仅有父目录索引" if info.get("indexLabel") else "缺少目录索引"
            )
    async with app.lib.control:
        if app.lib.restoring:
            raise Failure(409, "busy")
        return await app.db(_finish, cmd, entries)
