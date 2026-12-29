"""按账号批量读取有效值。网关连接只读，不触发建库、升级、索引重建。"""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from typing import Literal

from pydantic import Field

from . import rules
from .settings import Failure, Model
from .storage import digest

TEXT = ("title", "artist", "album", "albumArtist")
NUMBERS = ("year", "track", "discNumber")
KEYS = (*TEXT, *NUMBERS, "coverArt", "lyrics")
DEFAULT = dict.fromkeys(("enabled", *KEYS), True)
MANUAL = {"确认", "编辑", "专辑确认"}


class Preferences(Model):
    """仅允许管理端按分区修改白名单中的布尔设置。"""

    scope: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["read", "save"] = "read"
    flags: dict[str, bool] = Field(default_factory=dict)


def flags(db, scope):
    """未单独配置时使用默认值，损坏的配置禁止接管。"""
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='overlay_settings'"
    ).fetchone():
        return DEFAULT.copy()
    row = db.execute(
        "SELECT flags FROM overlay_settings WHERE scope=?", (scope,)
    ).fetchone()
    if not row:
        return DEFAULT.copy()
    values = json.loads(row[0])
    if (
        not isinstance(values, dict)
        or values.keys() != DEFAULT.keys()
        or any(type(v) is not bool for v in values.values())
    ):
        raise Failure(409, "invalid_input")
    return values


def settings(db, cmd):
    """在资料库事务中保存接管选项，随同资料库备份和恢复。"""
    if cmd.action == "save":
        if cmd.flags.keys() != DEFAULT.keys():
            raise Failure(400, "invalid_input")
        db.execute(
            "CREATE TABLE IF NOT EXISTS overlay_settings(scope TEXT PRIMARY KEY,flags TEXT NOT NULL)"
        )
        db.execute(
            "INSERT OR REPLACE INTO overlay_settings VALUES(?,?)",
            (cmd.scope, json.dumps(cmd.flags)),
        )
    return flags(db, cmd.scope)


def read(path, scope, fn, *args):
    """使用独立的短只读事务，锁冲突时快速回退。"""
    if path.is_symlink():
        return None
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.04)
    ) as db:
        db.execute("BEGIN")
        opts = flags(db, scope)
        if not opts["enabled"]:
            return None
        return fn(db, scope, opts, *args)


@dataclass
class Track:
    """仅在单次请求中保存小字段与资源摘要，避免列表读取大对象。"""

    tid: int
    sid: str
    identity: str
    summary: dict
    invalid_art: str = ""
    values: dict = field(default_factory=dict)
    priority: dict = field(default_factory=dict)

    def put(self, key, value, rank):
        """锁定优先，人工其次，自动值仅填空。"""
        if key not in KEYS or rank <= self.priority.get(key, 0):
            return
        self.priority[key] = rank
        self.values[key] = value

    def matches(self, song):
        """校验上游返回的文件标识，拒绝重用 ID、目录和视频。"""
        if str(song.get("id", "")) != self.sid or any(
            str(song.get(k)).lower() in ("true", "1") for k in ("isDir", "isVideo")
        ):
            return False
        if song.get("path") and song.get("size"):
            return self.identity == digest(song["path"], str(song["size"]))
        return not any(
            song.get(k) and self.summary.get(k) and str(song[k]) != str(self.summary[k])
            for k in ("albumId", "duration")
        )

    def art_id(self, scope):
        """封面标识绑定账号、文件和资源版本，不携带文件路径。"""
        return (
            f"zm1-{self.tid:x}-"
            + digest(scope, self.sid, self.identity, self.values["coverArt"])[:32]
        )


def tracks(db, scope, ids, albums=(), *, for_copy=False):
    """以集合查询加载有效事件、锁及仍与原始证据相符的修正。"""
    where = "sid IN (SELECT value FROM json_each(?))"
    args = [scope, json.dumps(list(ids))]
    if albums:
        where += (
            " OR json_extract(summary,'$.albumId') IN (SELECT value FROM json_each(?))"
        )
        args.append(json.dumps(list(albums)))
    rows = {}
    for tid, sid, identity, raw in db.execute(
        "SELECT id,sid,identity,summary FROM tracks WHERE scope=? AND review=0 AND identity IS NOT NULL AND ("
        + where
        + ")",
        args,
    ):
        if identity:
            rows[tid] = Track(tid, sid, identity, json.loads(raw or "{}"))
    if not rows:
        return {}
    group = json.dumps(list(rows))
    for (tid,) in db.execute(
        """SELECT track FROM observations
        WHERE track IN (SELECT value FROM json_each(?)) AND verified=1 AND source='资源'
        AND json_extract(value,'$."直连 getCoverArt"') IN ('无效图片','无资源','缺少引用')""",
        (group,),
    ):
        rows[tid].invalid_art = rows[tid].summary.get("coverArt", "")
    for tid, k, v, ref, decision, prior in db.execute(
        """
        SELECT c.track,c.field,e.value,e.resource,e.decision,json_extract(e.evidence,'$.trackIdentity')
        FROM online_current c JOIN online_events e ON e.id=c.event AND e.track=c.track AND e.field=c.field
        WHERE c.track IN (SELECT value FROM json_each(?))""",
        (group,),
    ):
        t = rows[tid]
        if prior and prior != digest(t.identity):
            continue
        if for_copy and k in ("composer", "lyricist", "genre") and decision == "编辑":
            t.values[k], t.priority[k] = v, 3
        if decision in MANUAL or decision == "自动":
            t.put(k, ref or v, 3 if decision in MANUAL else 1)
    for (
        tid,
        k,
        original,
        target,
        value,
        decision,
        confidence,
        raw,
        detail,
    ) in db.execute(
        """
        SELECT t.id,c.field,c.original,c.target,c.candidate,c.decision,c.confidence,
        json_extract(r.value,'$.'||c.field),json_extract(d.value,'$.'||c.field)
        FROM correction_runs a JOIN run_items i ON i.run=a.id JOIN corrections c ON c.signature=i.signature AND c.scope=a.scope
        JOIN tracks t ON t.scope=c.scope AND t.sid=c.sid
        LEFT JOIN observations r ON r.track=t.id AND r.verified=1 AND r.source='原曲'
        LEFT JOIN observations d ON d.track=t.id AND d.verified=1 AND d.source='getSong'
        WHERE a.active=1 AND a.scope=? AND t.id IN (SELECT value FROM json_each(?))
        AND c.field IN ('title','artist','album','albumArtist','year','track','discNumber')
        AND (c.decision='确认' OR (c.decision='' AND c.confidence='高'))""",
        (scope, group),
    ):
        if k not in TEXT + NUMBERS or not value:
            continue
        if (original or "", target or "") == (
            str(raw or ""),
            str(detail or ""),
        ):
            rows[tid].put(k, value, 3 if decision else 2)
    for tid, k, value in db.execute(
        "SELECT track,field,value FROM field_locks WHERE track IN (SELECT value FROM json_each(?))",
        (group,),
    ):
        if k == "coverArt" and not (value or "").startswith("data:image/"):
            value = None
        elif k in ("coverArt", "lyrics"):
            value = digest(value) if value else None
        if for_copy and k in ("composer", "lyricist", "genre"):
            rows[tid].values[k], rows[tid].priority[k] = value, 4
        rows[tid].put(k, value, 4)
    if for_copy:
        return {t.sid: t for t in rows.values()}
    missing = [
        t.tid
        for t in rows.values()
        if "coverArt" not in t.priority
        and (not t.summary.get("coverArt") or t.invalid_art)
    ]
    if missing:
        for tid, preview in db.execute(
            """SELECT a.track,a.preview FROM assets a JOIN observations o ON o.track=a.track
            AND o.source='原曲' AND o.verified=1 WHERE a.track IN (SELECT value FROM json_each(?))
            AND length(a.preview) BETWEEN 1 AND 2000000""",
            (json.dumps(missing),),
        ):
            if preview.startswith("data:image/"):
                rows[tid].put("coverArt", digest(preview), 1)
    return {t.sid: t for t in rows.values()}


def resource(db, t, k):
    """只加载本曲当前资源，锁定的本地资源可回读其原始内容。"""
    ref = t.values.get(k)
    if k == "lyrics" and k not in t.priority:
        row = db.execute(
            """SELECT json_extract(value,'$.lyrics') FROM observations
            WHERE track=? AND verified=1 AND source IN ('原曲','伴随')
            AND json_extract(value,'$.lyrics')!='' ORDER BY source='原曲' DESC LIMIT 1""",
            (t.tid,),
        ).fetchone()
        return row[0] if row else None
    if not ref:
        return None
    row = db.execute(
        "SELECT content FROM online_resources WHERE hash=?", (ref,)
    ).fetchone()
    if not row and k == "coverArt" and t.priority[k] == 1:
        row = db.execute(
            "SELECT preview FROM assets WHERE track=?", (t.tid,)
        ).fetchone()
    if not row and t.priority[k] == 4:
        row = db.execute(
            "SELECT value FROM field_locks WHERE track=? AND field=?", (t.tid, k)
        ).fetchone()
    if row and row[0] and digest(row[0]) == ref:
        return row[0]
    return None


def effective(track, opts, song):
    """只输出允许覆盖的字段，保留上游有效值、标识与播放参数。"""
    out = {}
    for k in TEXT + NUMBERS:
        v = track.values.get(k)
        if (
            not opts[k]
            or not v
            or track.priority[k] == 1
            and rules.validity(k, song.get(k)) == "有效"
        ):
            continue
        if k in NUMBERS:
            n = rules.number(k, str(v))
            if n and n.isdigit() and 0 < int(n) <= 9999:
                out[k] = int(n)
        elif isinstance(v, str) and len(v) <= 512 and v.isprintable():
            out[k] = v
    return out
