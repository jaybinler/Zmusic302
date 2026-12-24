"""以同发行版为单位预览并确认，浏览器只回传服务端令牌、字段和曲目标识。"""

import json
import time
from collections import defaultdict

from . import batch_store, enrichment, rescore, series, workspace
from .online import Request
from .settings import Failure
from .storage import digest

FIELDS = {"albumArtist", "year", "album", "discNumber", "track"}


def _choices(db, cmd):
    groups = defaultdict(dict)
    enabled = {
        s for (s,) in db.execute("SELECT source FROM online_sources WHERE enabled=1")
    }
    for i in series.pending(db, cmd.scope, series.family(db, cmd.scope, cmd.batch)):
        if i["review"]:
            continue
        snap = enrichment.snapshot(db, cmd.scope, i["sid"])
        if snap["version"] != i["version"]:
            continue
        local = snap["local"]
        album = workspace.album_key(local)
        if album == "unknown":
            continue
        gaps = set(json.loads(i["remaining"] or i["fields"])) & set(
            local["missing"]
        ) - set(local["manual"]) - set(snap["locked"]) - batch_store.ignored_fields(
            db, i["track"], i["version"]
        )
        if not gaps & FIELDS:
            continue
        for r in rescore.rank(local, json.loads(i["candidates"])):
            p = r["points"]
            if (
                r["source"] not in enabled
                or not r.get("release")
                or not r.get("album")
                or not p["曲名"]
                or not p["歌手"]
                or not p["版本"]
                or r.get("edition")
                or any(c.endswith("不一致") for c in r["conflicts"])
            ):
                continue
            values = {
                k: r[k]
                for k in sorted(gaps & FIELDS)
                if r.get(k)
                and not local.get(k)
                and k not in r["blocked"]
                and (k not in ("discNumber", "track") or p["时长"])
            }
            if not values:
                continue
            key = (album, r["source"], r["release"], r["album"])
            entries = groups[key]
            if i["sid"] in entries:
                if entries[i["sid"]] and entries[i["sid"]][2] != values:
                    entries[i["sid"]] = None
                continue
            entries[i["sid"]] = (dict(i), r, values, local.get("album", ""))
    for (album, src, release, name), rows in groups.items():
        rows = {k: v for k, v in rows.items() if v}
        if len(rows) < 2 or len({r[1]["id"] for r in rows.values()}) != len(rows):
            continue
        if any(
            len({v[2][k] for v in rows.values() if k in v[2]}) > 1
            for k in ("year", "albumArtist", "album")
        ):
            continue
        marks = [
            (sid, i["version"], i["batch"], i["remaining"], values, r["id"])
            for sid, (i, r, values, _) in rows.items()
        ]
        yield (
            dict(
                token=digest(cmd.scope, cmd.batch, album, src, release, name, marks),
                album=name,
                source=src,
                release=release,
                tracks=[
                    dict(sid=sid, title=i["title"], current=current, values=values)
                    for sid, (i, r, values, current) in rows.items()
                ],
            ),
            rows,
        )


def review(db, cmd):
    """在写事务内重算整组证据。任一字段变化令旧预览失效，写入可按子批次撤销。"""
    if cmd.action == "groups":
        choices = [g for g, _ in _choices(db, cmd)]
        return dict(
            groups=choices[cmd.page * 10 : cmd.page * 10 + 10],
            total=len(choices),
            songs=len({t["sid"] for g in choices for t in g["tracks"]}),
        )
    db.execute("BEGIN IMMEDIATE")
    for group, rows in _choices(db, cmd):
        if cmd.token != group["token"]:
            continue
        if (
            not cmd.ids
            or not set(cmd.ids) <= rows.keys()
            or not cmd.fields
            or not set(cmd.fields) <= FIELDS
        ):
            raise Failure(400, "invalid_input")
        opt = json.loads(batch_store._job(db, cmd.scope, cmd.batch)["options"])
        opt = dict(
            parent=cmd.batch,
            groupReview=True,
            auto=True,
            mode="smart",
            sources=opt["sources"],
            fields=cmd.fields,
            details=[],
            delay=0,
        )
        bid = db.execute(
            "INSERT INTO batches(scope,state,stamp,options) VALUES(?,'运行中',?,?)",
            (cmd.scope, int(time.time()), json.dumps(opt)),
        ).lastrowid
        changed = 0
        for sid in sorted(set(cmd.ids)):
            i, r, values, _ = rows[sid]
            selected = sorted(set(values) & set(cmd.fields))
            if not selected:
                continue
            req = Request(
                action="search",
                scope=cmd.scope,
                sid=sid,
                version=i["version"],
                fields=selected,
            )
            snap = enrichment.commit(db, req, r, "专辑确认")
            db.executemany(
                "INSERT INTO batch_events VALUES(?,?)",
                ((snap["current"][k], bid) for k in selected),
            )
            remaining = [
                k
                for k in json.loads(i["remaining"] or i["fields"])
                if k not in selected
            ]
            state = "待复核" if remaining else "成功"
            db.execute(
                """INSERT INTO batch_items(batch,track,state,version,signature,fields,title,reason,candidates,remaining,original)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    bid,
                    i["track"],
                    state,
                    snap["version"],
                    cmd.token,
                    json.dumps(selected),
                    i["title"],
                    "人工按专辑确认",
                    i["candidates"],
                    json.dumps(remaining),
                    state,
                ),
            )
            db.execute(
                "INSERT INTO fill_metrics VALUES(?,?,?,?,0)",
                (bid, i["track"], i["batch"], state),
            )
            db.execute(
                "INSERT OR IGNORE INTO scan_links SELECT scan,? FROM scan_links WHERE batch=?",
                (bid, i["batch"]),
            )
            changed += len(selected)
        if not changed:
            raise Failure(400, "invalid_input")
        db.execute(
            "UPDATE batches SET state='完成',ended=? WHERE id=?",
            (int(time.time()), bid),
        )
        return dict(batch=bid, changed=changed)
    raise Failure(409, "selection_changed")
