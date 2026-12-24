"""从批次关系和当前有效事件计算累计值，不改写历史统计。"""

import json
from collections import Counter, defaultdict

from . import enrichment
from .fill import ITEMS
from .settings import Failure

MIGRATION = """
BEGIN;
CREATE TABLE IF NOT EXISTS fill_links(batch INTEGER,track INTEGER,parent INTEGER REFERENCES batches,
 PRIMARY KEY(batch,track), FOREIGN KEY(batch,track) REFERENCES batch_items(batch,track) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS album_preferences(scope TEXT PRIMARY KEY,enabled INTEGER);
CREATE TABLE IF NOT EXISTS source_health(source TEXT PRIMARY KEY,until INTEGER,code TEXT);
PRAGMA user_version=13;
COMMIT;
"""


def family(db, scope, bid):
    """限制为同一分区、同一根任务的重评和重试子树。"""
    links = {
        i: p or r
        for i, p, r in db.execute(
            """SELECT id,json_extract(options,'$.parent'),json_extract(options,'$.retryOf') FROM batches WHERE scope=? ORDER BY id""",
            (scope,),
        )
    }
    if bid not in links:
        raise Failure(404, "not_found")
    roots = {}
    for i, p in links.items():
        roots[i] = roots.get(p, i)
    return [i for i in roots if roots[i] == roots[bid]]


def pending(db, scope, ids):
    """每首仅返回最近的有效待办，保留其实际父批次。"""
    return db.execute(
        ITEMS
        + """SELECT * FROM (SELECT i.*,t.sid,t.review,
        row_number() OVER(PARTITION BY i.track ORDER BY i.batch DESC) rn
        FROM live i JOIN tracks t ON t.id=i.track JOIN batches b ON b.id=i.batch
        WHERE i.batch IN (SELECT value FROM json_each(?)) AND t.scope=? AND b.scope=t.scope
        AND b.state IN ('完成','已取消') AND i.state='待复核' AND i.route NOT IN ('已转交','已回退'))
        WHERE rn=1 ORDER BY track""",
        (json.dumps(ids), scope),
    )


def parent(db, item, opt):
    """联合批次逐曲绑定原始待办。"""
    if not opt.get("joint"):
        return opt
    row = db.execute(
        "SELECT parent FROM fill_links WHERE batch=? AND track=?",
        (item["batch"], item["track"]),
    ).fetchone()
    if not row:
        raise Failure(409, "selection_changed")
    return dict(opt, parent=row[0])


def report(db, cmd):
    """根任务原始有效目标作为固定分母，仅当前仍生效的写入计入覆盖率。"""
    ids = family(db, cmd.scope, cmd.batch)
    root = cmd.baseline or ids[0]
    if root not in ids:
        raise Failure(400, "invalid_input")
    measured = [i for i in ids if i >= root]
    counts = Counter()
    fields = defaultdict(Counter)
    sources = Counter()
    calls = Counter()
    routes = Counter(r["route"] for r in pending(db, cmd.scope, ids) if not r["review"])
    for (raw,) in db.execute(
        "SELECT calls FROM fill_diagnostics WHERE batch IN (SELECT value FROM json_each(?))",
        (json.dumps(measured),),
    ):
        calls.update(json.loads(raw))
    events = {}
    for eid, track, key, decision, src, bid in db.execute(
        """SELECT e.id,e.track,e.field,e.decision,case when e.field='coverArt' then coalesce(json_extract(e.evidence,'$.coverSource'),json_extract(e.evidence,'$.source')) else json_extract(e.evidence,'$.source') end,b.batch
      FROM online_events e JOIN batch_events b ON b.event=e.id WHERE b.batch IN (SELECT value FROM json_each(?))""",
        (json.dumps(measured),),
    ):
        events[eid] = (decision, src, bid)
    byBatch = Counter()
    for row in db.execute(
        """SELECT i.fields,t.sid,t.review FROM batch_items i JOIN tracks t ON t.id=i.track
        WHERE batch=? AND t.scope=? AND i.state NOT IN ('已取消','跳过','待执行')""",
        (root, cmd.scope),
    ):
        goals = set(json.loads(row["fields"]))
        if not goals:
            continue
        counts["songs"] += 1
        snap = None if row["review"] else enrichment.snapshot(db, cmd.scope, row["sid"])
        hit = 0
        for k in goals:
            fields[k]["target"] += 1
            counts["target"] += 1
            if not snap:
                category = "unknown"
            else:
                current = snap["current"].get(k)
                if current in events:
                    decision, src, bid = events[current]
                    category = (
                        "manual"
                        if decision != "自动"
                        else "local"
                        if src == "library"
                        else "online"
                    )
                    sources[src or "unknown"] += 1
                    byBatch[bid] += 1
                    hit += category != "manual"
                elif snap["local"].get(k) or current:
                    category = "manual" if k in snap["local"]["manual"] else "external"
                else:
                    category = "missing" if k in snap["local"]["missing"] else "unknown"
            fields[k][category] += 1
            counts[category] += 1
        counts["touched"] += hit > 0
        counts["complete"] += hit == len(goals)
    return dict(
        root=root,
        batches=ids,
        measured=measured,
        counts=counts,
        fields=fields,
        byBatch=byBatch,
        sources=sources,
        calls=calls,
        routes=routes,
    )
