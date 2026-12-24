"""按任务保存阶段证据、重试选择及历史清理。"""

import json
import time
from collections import Counter

from .cdn import approved as host_approved
from .settings import Failure
from .storage import digest

MIGRATION = """
BEGIN;
CREATE TABLE stages(task INTEGER REFERENCES tasks,sid TEXT,stage TEXT,status TEXT,reason TEXT DEFAULT '',host TEXT DEFAULT '',fmt TEXT,stamp INTEGER,PRIMARY KEY(task,sid,stage));
CREATE INDEX stages_host ON stages(host,task);
CREATE TABLE covers(track INTEGER PRIMARY KEY REFERENCES tracks,preview TEXT,signature TEXT);
CREATE TABLE retry_links(task INTEGER PRIMARY KEY REFERENCES tasks,parent INTEGER REFERENCES tasks);
INSERT OR IGNORE INTO stages
 SELECT w.task,w.sid,j.key,'失败',coalesce(nullif(j.value,''),'未知'),'',w.fmt,w.stamp FROM work w,json_each(w.errors) j;
INSERT OR IGNORE INTO stages
 SELECT f.task,f.sid,'未知','失败',coalesce(nullif(f.reason,''),'未知'),'',coalesce(w.fmt,'-'),w.stamp
 FROM failures f LEFT JOIN work w ON w.task=f.task AND w.sid=f.sid
 WHERE NOT EXISTS(SELECT 1 FROM stages s WHERE s.task=f.task AND s.sid=f.sid AND s.reason=f.reason);
PRAGMA user_version=4;
COMMIT;
"""


def record(db, task, sid, item):
    """每个阶段独立登记，绝不写入签名地址。"""
    states = item.get("stages", {}).copy()
    for src in item["values"]:
        if src not in ("资源", "文件序号", "歌词指纹", "搜索证据", "标签证据"):
            states[src] = "成功"
    for k, v in item["values"].get("资源", {}).items():
        states.setdefault(k, v)
    errors = item["errors"]
    states.update(dict.fromkeys(errors, "失败"))
    db.executemany(
        "INSERT OR REPLACE INTO stages VALUES(?,?,?,?,?,?,?,?)",
        [
            (
                task,
                sid,
                k,
                v,
                errors.get(k, ""),
                item.get("hosts", {}).get(k, "") if k in errors else "",
                item["fmt"],
                int(time.time()),
            )
            for k, v in states.items()
        ],
    )


def issues(db, cmd, all_rows=False):
    """同一过滤条件用于明细、导出和重试，按曲目去重。"""
    task = db.execute(
        "SELECT * FROM tasks WHERE scope=? AND id=?", (cmd.scope, cmd.tid)
    ).fetchone()
    if not task:
        raise Failure(404, "no_task")
    where = "task=? AND status='失败'"
    args = [cmd.tid]
    for key in ("stage", "fmt", "reason", "host"):
        if getattr(cmd, key):
            if key == "reason" and cmd.reason == "invalid_audio":
                where += " AND (reason=? OR reason GLOB 'invalid_audio_*')"
            else:
                where += " AND " + key + "=?"
            args.append(getattr(cmd, key))
    rows = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM stages WHERE " + where + " ORDER BY sid,stage", args
        )
    ]
    if all_rows:
        return rows
    stats = {
        k: Counter(r[k] for r in rows if r[k])
        for k in ("stage", "reason", "fmt", "host")
    }
    options = json.loads(task["options"])
    hosts = [
        dict(r)
        for r in db.execute(
            """SELECT host,count(*) AS failures,count(distinct sid) AS tracks,max(stamp) AS last FROM stages WHERE task=? AND status='失败' AND host!='' GROUP BY host""",
            (cmd.tid,),
        )
    ]
    recovery = [
        dict(r)
        for r in db.execute(
            """SELECT t.id,t.done,t.bytes,t.status,count(distinct CASE WHEN w.state NOT IN ('待处理','失败','跳过') AND w.errors='{}' THEN w.sid END) recovered FROM retry_links l JOIN tasks t ON t.id=l.task LEFT JOIN work w ON w.task=t.id WHERE l.parent=? GROUP BY t.id""",
            (cmd.tid,),
        )
    ]
    plan = _plan(task["kind"], options, rows)
    return {
        "retry_kind": plan[0],
        "retry_sidecars": plan[1]["sidecars"],
        "total": len(rows),
        "count": len({r["sid"] for r in rows}),
        "rows": rows[cmd.page * 40 : cmd.page * 40 + 40],
        "stats": stats,
        "hosts": hosts,
        "options": options,
        "recovery": recovery,
        "kind": task["kind"],
        "token": digest(cmd.tid, rows),
        "done": task["done"],
    }


def retry(db, cmd, scope, approved):
    """验证来源任务与预览一致，仅选择筛选命中的曲目。"""
    if cmd.scope and cmd.scope != scope:
        raise Failure(403, "scope_mismatch")
    row = db.execute(
        "SELECT kind,options FROM tasks WHERE scope=? AND id=?", (scope, cmd.tid)
    ).fetchone()
    if not row:
        raise Failure(404, "no_task")
    rows = issues(db, cmd, True)
    if (cmd.token or cmd.host or cmd.stage or cmd.fmt or cmd.reason) and digest(
        cmd.tid, rows
    ) != cmd.token:
        raise Failure(409, "selection_changed")
    if not rows:
        raise Failure(409, "no_task")
    if any(r["host"] and not host_approved(r["host"], approved) for r in rows):
        raise Failure(409, "unapproved_host")
    options = json.loads(row[1])
    kind, opts = _plan(row[0], options, rows)
    opts.update(
        parent=cmd.tid,
        range="筛选重试",
        stage=cmd.stage,
        host=cmd.host,
        reason=cmd.reason,
        fmt=cmd.fmt,
    )
    return kind, list(dict.fromkeys(r["sid"] for r in rows)), opts


def _plan(kind, options, rows):
    opts = {k: options.get(k, False) for k in ("local", "sidecars")}
    opts["part"] = options.get("part", "both")
    opts["inspect_id3"] = bool(options.get("inspect_id3", False))
    if kind not in ("tags", "probe", "companions", "search"):
        kind = "full"
    stages = {r["stage"] for r in rows}
    if stages <= {"伴随", "伴随封面", "LRC"}:
        kind = "companions"
        if stages == {"LRC"}:
            opts["part"] = "lrc"
        if stages == {"伴随封面"}:
            opts["part"] = "cover"
    elif stages == {"原曲"}:
        kind = "tags"
        opts["sidecars"] = False
    elif stages <= {"直连 search3", "网关 search3"}:
        kind = "search"
    if kind == "search":
        opts["sidecars"] = False
    if kind == "companions":
        opts["sidecars"] = True
    return kind, opts


def _duplicate_tasks(db, rows):
    """仅选择参数、证据和阶段完全重复的旧任务，至少保留同组最新一份。"""
    seen = set()
    selected = []
    for row in reversed(rows):
        if not row["n"]:
            continue
        tid = row["id"]
        parts = []
        for sql in (
            "SELECT kind,status,options,error FROM tasks WHERE id=?",
            "SELECT sid,state,fmt,audio,extra,evidence,errors,result,frozen FROM work WHERE task=? ORDER BY sid",
            "SELECT sid,stage,status,reason,host,fmt FROM stages WHERE task=? ORDER BY sid,stage",
        ):
            parts.append(digest([digest(*r) for r in db.execute(sql, (tid,))]))
        key = tuple(parts)
        if key in seen:
            selected.append(row)
        seen.add(key)
    return selected[::-1]


def cleanup(db, cmd, cat):
    """仅回收已结案的历史快照，保留当前资料、有效关联和重试链。"""
    from .fill import ITEMS

    candidates = db.execute(
        ITEMS
        + """SELECT t.id,t.started,t.status,CASE
        WHEN t.status NOT IN ('完成','部分失败','已取消','失败') THEN '扫描仍在进行或可恢复'
        WHEN EXISTS(SELECT 1 FROM work x WHERE x.task=t.id AND x.state='待处理') THEN '仍有待执行曲目'
        WHEN EXISTS(SELECT 1 FROM retry_links WHERE parent=t.id) THEN '重试任务依赖'
        WHEN EXISTS(SELECT 1 FROM scan_dispatch WHERE scan=t.id AND state IN ('等待','等待来源')) THEN '等待自动补全'
        WHEN EXISTS(SELECT 1 FROM scan_links l JOIN batches b ON b.id=l.batch WHERE scan=t.id AND b.state IN ('运行中','暂停','中断')) THEN '关联补全未结束'
        WHEN EXISTS(SELECT 1 FROM scan_links l JOIN live i ON i.batch=l.batch WHERE scan=t.id AND i.state='待复核' AND i.route NOT IN ('已回退','已转交')) THEN '仍有待复核歌曲'
        END reason FROM tasks t WHERE t.scope=? AND (?=0 OR t.id=?) AND (?=0 OR t.started<?) ORDER BY t.id""",
        (cmd.scope, cmd.tid, cmd.tid, cmd.before, cmd.before),
    ).fetchall()
    protected = [
        dict(id=r["id"], reason=r["reason"]) for r in candidates if r["reason"]
    ]
    eligible = [r["id"] for r in candidates if not r["reason"]]
    rows = db.execute(
        """SELECT t.id,t.started,t.status,count(w.sid) n,coalesce(sum(length(cast(w.evidence AS blob))+length(cast(w.errors AS blob))+coalesce(length(cast(w.frozen AS blob)),0)),0) bytes
        FROM tasks t LEFT JOIN work w ON t.id=w.task WHERE t.id IN (SELECT value FROM json_each(?)) GROUP BY t.id ORDER BY t.id""",
        (json.dumps(eligible),),
    ).fetchall()
    if cmd.duplicates_only:
        rows = _duplicate_tasks(db, rows)
    ids = [r["id"] for r in rows]
    raw = json.dumps(ids)
    duplicates = db.execute(
        """SELECT coalesce(sum(n-1),0) FROM (SELECT count(*) n FROM work WHERE task IN (SELECT value FROM json_each(?)) GROUP BY sid,evidence,errors HAVING count(*)>1)""",
        (raw,),
    ).fetchone()[0]
    token = digest(
        cmd.scope, cmd.duplicates_only, cmd.before, cmd.tid, [tuple(r) for r in rows]
    )
    info = {
        "ids": ids,
        "protected": protected,
        "duplicates": sum(r["n"] for r in rows) if cmd.duplicates_only else duplicates,
        "bytes": sum(r["bytes"] for r in rows),
        "token": token,
    }
    if cmd.action == "estimate":
        return info
    if not ids or not (cmd.tid or cmd.before) or token != cmd.token:
        raise Failure(409, "selection_changed")
    from .catalog import _check

    info.update(cat.maintain(db, "backup", ""))
    for name in ("retry_links", "stages", "failures", "work", "tasks"):
        key = "id" if name == "tasks" else "task"
        db.execute(
            f"DELETE FROM {name} WHERE {key} IN (SELECT value FROM json_each(?))",
            (raw,),
        )
    _check(db)
    db.commit()
    db.execute("VACUUM")
    _check(db)
    return info


def stages(db, cmd):
    """逐曲阶段与汇总均限制在选定任务及分区。"""
    rows = [
        dict(r)
        for r in db.execute(
            "SELECT s.* FROM stages s JOIN tasks t ON t.id=s.task WHERE t.scope=? AND task=? ORDER BY sid,stage",
            (cmd.scope, cmd.tid),
        )
    ]
    summary = Counter((r["stage"], r["status"]) for r in rows)
    return {
        "total": len(rows),
        "rows": rows[cmd.page * 40 : cmd.page * 40 + 40],
        "summary": [[k, v, n] for (k, v), n in summary.items()],
    }


def thumbnail(data):
    """将已核验封面转换为小尺寸 JPEG。"""
    import base64
    import io

    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        image.thumbnail((192, 192))
        buf = io.BytesIO()
        image.convert("RGB").save(buf, "JPEG")
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def cache_cover(db, scope, sid, data):
    """只缓存解码成功的缩略图，不存链接。"""
    tid = db.execute(
        "SELECT id FROM tracks WHERE scope=? AND sid=?", (scope, sid)
    ).fetchone()[0]
    db.execute("DELETE FROM covers WHERE track=?", (tid,))
    if data:
        preview = thumbnail(data)
        db.execute("INSERT INTO covers VALUES(?,?,?)", (tid, preview, digest(preview)))


def without_resource(db, scope, selected, part):
    """只筛选已确认缺失且无有效替代来源的曲目。"""
    selected = set(selected)
    result = []
    for sid, value, summary in db.execute(
        "SELECT sid,value,summary FROM tracks JOIN observations ON track=tracks.id WHERE scope=? AND verified=1 AND source='资源' ORDER BY tracks.id",
        (scope,),
    ):
        if sid not in selected:
            continue
        res = json.loads(value)
        cover = (
            (
                not json.loads(summary).get("coverArt")
                or res.get("直连 getCoverArt") in ("无效图片", "无资源")
            )
            and res.get("伴随封面") != "可用"
            and res.get("内嵌封面") != "可用"
        )
        lyrics = res.get("直连 getLyricsBySongId") == "无资源" and not any(
            v in ("纯文本", "同步歌词", "可用")
            for k, v in res.items()
            if "Lyrics" in k or k in ("LRC", "内嵌歌词")
        )
        if (part != "lrc" and cover) or (part != "cover" and lyrics):
            result.append(sid)
    return result


def _task_rows(db, cmd):
    """从指定任务的快照取全量明细，不读取当前曲目。"""
    from .review import _search_row
    from .rules import FIELDS

    if (
        not cmd.tid
        or not db.execute(
            "SELECT 1 FROM tasks WHERE scope=? AND id=?", (cmd.scope, cmd.tid)
        ).fetchone()
    ):
        raise Failure(404, "no_task")
    stages = {}
    for sid, stage, status, reason in db.execute(
        "SELECT sid,stage,status,reason FROM stages WHERE task=? ORDER BY stage",
        (cmd.tid,),
    ):
        stages.setdefault(sid, []).append(f"{stage} {status} {reason}".strip())
    rows = []
    for w in db.execute("SELECT * FROM work WHERE task=? ORDER BY rowid", (cmd.tid,)):
        v = json.loads(w["evidence"])
        sid = w["sid"]
        tags = v.get("标签证据", {})
        row = {k: w[k] for k in ("sid", "state", "fmt", "audio", "extra", "stamp")}
        row.update(
            stages="；".join(stages.get(sid, [])) or "无阶段记录",
            errors="；".join(f"{k} {x}" for k, x in json.loads(w["errors"]).items()),
            **_search_row(sid, v),
        )
        row.pop("reason")
        for k in (
            *FIELDS,
            "停止",
            "读取字节",
            "格式",
            "探测",
            "核查",
            "标签异常",
            "ID3v1",
            "ID3v2",
        ):
            if k in tags:
                row["证据_" + k] = tags[k]
        for source in ("原曲", "getSong", "search3", "网关搜索", "网关详情"):
            for k in FIELDS:
                if k in v.get(source, {}):
                    row[source + "_" + k] = v[source][k]
        rows.append(row)
    if not rows:
        raise Failure(409, "no_snapshot")
    return rows


def export(db, cmd):
    """白名单字段导出，匿名化曲目标识并清除可执行单元格。"""
    import re

    from . import investigation, quality

    if cmd.name == "quality":
        from .review import overview

        rows = overview(db, cmd, True)
    elif cmd.name == "task":
        rows = _task_rows(db, cmd)
    elif cmd.name == "issues":
        rows = issues(db, cmd, True)
    elif cmd.name == "differences":
        rows = quality.differences(db, cmd, True)
    elif cmd.name == "report":
        info = investigation.analyze(db, cmd)
        rows = [
            dict(section="字段", field=k, source=s, **counts)
            for k, v in info["stats"].items()
            for s, counts in v.items()
        ]
        for section in ("pairs", "assets"):
            rows.extend(
                dict(section=section, field=k, **counts)
                for k, counts in info[section].items()
            )
        rows.append(
            dict(
                section="汇总",
                **{
                    k: info[k]
                    for k in ("total", "tracks", "candidates", "conflicts", "lyrics")
                },
            )
        )
    else:
        raise Failure(400, "invalid_input")

    def safe(k, v):
        if k == "sid":
            return digest(cmd.scope, v)[:12]
        if not isinstance(v, str):
            return v
        if re.search(
            r"(?i)(://|authorization|bearer |api_key=|secret=|signature=|access_key=|[?&](?:u|p|s|t|auth)=|[/\\].*[/\\]|token=|password=|cookie|^[a-z]:|^/|[?&]sig=)",
            v,
        ):
            return "已隐藏"
        return (
            "'" + v
            if v.lstrip().startswith(("=", "+", "-", "@"))
            or v.startswith(("\t", "\r", "\n"))
            else v
        )

    exported = int(time.time())
    for row in rows:
        for raw, normalized in (("left", "a"), ("right", "b")):
            if raw in row and safe(raw, row[raw]) == "已隐藏":
                row[normalized] = "已隐藏"
                for name in ("candidate", "effective", "previous"):
                    if name in row:
                        row[name] = "已隐藏"
    return [
        dict(
            partition=cmd.scope[:10],
            filters=" | ".join(
                f"{k}={safe(k, getattr(cmd, k))}"
                for k in (
                    "stage",
                    "reason",
                    "fmt",
                    "host",
                    "source",
                    "target",
                    "missing",
                )
                if getattr(cmd, k) and (k != "target" or cmd.name == "differences")
            ),
            task=cmd.tid
            or ("最近调查" if cmd.latest else "选曲" if cmd.ids else "全库"),
            exported=exported,
            common="、".join(
                s
                for s in cmd.sources
                if s
                in (
                    "原曲",
                    "search3",
                    "getSong",
                    "网关搜索",
                    "网关详情",
                    "音流",
                    "极音乐界面",
                )
            ),
            basis="已验证样本，未验证不计缺失",
            **{k: safe(k, v) for k, v in row.items() if k != "task"},
        )
        for row in rows
    ]
