"""仅在逐首授权后补取一次平台详情。只把校验摘要附加到验证快照。"""

import json

from . import (
    batch_store,
    directory_match,
    enrichment,
    rescore,
    validation,
    validation_evidence,
)
from .settings import Failure
from .storage import digest


def _prepare(db, cmd):
    if not cmd.consent:
        raise Failure(403, "invalid_input")
    if validation.job(db, cmd)["state"] != "完成":
        raise Failure(409, "busy")
    row = db.execute(
        """SELECT i.sample,i.result,t.identity FROM trial_items i JOIN tracks t ON i.track=t.id
        WHERE i.trial=? AND i.track=? AND t.scope=? AND t.review=0""",
        (cmd.trial, cmd.track, cmd.scope),
    ).fetchone()
    if not row or not row[1]:
        raise Failure(409, "selection_changed")
    sample, result = json.loads(row[0]), json.loads(row[1])
    if (
        row[2] != sample["identity"]
        or result.get("resourceProof")
        or result.get("pending")
        or result.get("status") == "未选中"
    ):
        raise Failure(409, "selection_changed")
    snap = enrichment.snapshot(db, cmd.scope, sample["sid"])
    if snap["track"] != cmd.track:
        raise Failure(409, "selection_changed")
    # 同专其他快照也影响整专决策，必须与页面的上下文一致。
    album = sample["album"]
    peers = [dict(sample=sample, result=result)]
    groups = {}
    if album:
        group = db.execute(
            "SELECT songs,result FROM trial_albums WHERE trial=? AND album=?",
            (cmd.trial, album),
        ).fetchone()
        if group:
            groups[album] = dict(
                songs=json.loads(group[0]), record=json.loads(group[1] or "{}")
            )
            peers.extend(
                dict(sample=json.loads(raw), result=json.loads(saved or "{}"))
                for raw, saved in db.execute(
                    "SELECT sample,result FROM trial_items WHERE trial=? AND track!=? AND json_extract(sample,'$.album')=?",
                    (cmd.trial, cmd.track, album),
                )
            )
    view = validation.replay(peers, groups)["items"][0]
    fields = set(view["diagnostic"].get("resourcePending", []))
    protected = (
        set(snap["local"]["manual"])
        | set(snap["locked"])
        | set(batch_store.ignored_fields(db, cmd.track, snap["version"]))
    )
    if (
        not fields
        or fields & protected
        or not fields.issubset(snap["local"]["missing"])
    ):
        raise Failure(409, "selection_changed")
    if proof := view["diagnostic"].get("directoryTarget"):
        target = directory_match.resource_target(sample, result, fields, proof)
    else:
        target = validation_evidence.resource_target(sample, result, fields)
    if not target or target["source"] != cmd.resource_source:
        raise Failure(409, "selection_changed")
    return sample["local"], target, fields, digest(row[0], row[1], snap["version"])


def _finish(db, cmd, token, detail):
    local, target, fields, current = _prepare(db, cmd)
    keys = ("source", "id", "release")
    if current != token or not detail or any(detail.get(k) != target[k] for k in keys):
        raise Failure(409, "selection_changed")
    ranked = rescore.rank(local, [detail])
    if (
        not ranked
        or not rescore.aligned(local, ranked[0])
        or not all(
            ranked[0]["points"][k] for k in ("曲名", "歌手", "专辑", "时长", "版本")
        )
    ):
        raise Failure(409, "selection_changed")
    chosen, _ = rescore.decide(local, ranked, sorted(fields), "smart")
    if not chosen and (detail.get("coverError") or detail.get("lyricError")):
        raise Failure(502, "upstream_error")
    proof = {k: target[k] for k in keys}
    proof["values"] = {k: digest(r[k])[:12] for k, r in chosen.items()}
    db.execute(
        """UPDATE trial_items SET result=json_set(result,'$.resourceProof',json(?))
        WHERE trial=? AND track=?""",
        (json.dumps(proof), cmd.trial, cmd.track),
    )
    return validation.command(db, cmd.model_copy(update={"action": "view"}))


async def fetch(app, cmd):
    """网络请求不持有资料库互斥锁，完成时重新校验分区、身份、人工保护及快照。"""
    async with app.lib.control:
        if app.lib.restoring:
            raise Failure(409, "busy")
        local, row, _, token = await app.db(_prepare, cmd)
    detail = await app.online.resources(cmd, local, row)
    async with app.lib.control:
        if app.lib.restoring:
            raise Failure(409, "busy")
        return await app.db(_finish, cmd, token, detail)
