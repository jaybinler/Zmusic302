"""当前分区的只读补全预评估，结果不保存到验证任务或正式资料。"""

import json
from collections import Counter, defaultdict

from . import (
    album_match,
    batch_store,
    enrichment,
    evidence,
    field_policy,
    identifiers,
    matching,
    recognition,
    rules,
    validation,
)
from .settings import Failure


def _history(db, scope):
    # 不用已回退、转交或仍在运行的候选。只取最近的一份，避免重复投票。
    rows = db.execute(
        batch_store.ITEMS
        + """
        SELECT i.track,i.version,i.candidates,i.batch FROM live i JOIN batches b ON i.batch=b.id
        JOIN tracks t ON t.id=i.track WHERE t.scope=? AND b.scope=? AND t.review=0
        AND b.state IN ('完成','已取消') AND i.state IN ('成功','待复核','已复核')
        AND i.route NOT IN ('已转交','已回退') ORDER BY i.batch DESC""",
        (scope, scope),
    )
    latest = {}
    for tid, version, raw, bid in rows:
        if tid not in latest:
            latest[tid] = (version, raw, bid)
    return latest


def _trials(db, scope):
    saved = {}
    for tid, trial, raw, result, verdict in db.execute(
        """
        SELECT i.track,i.trial,i.sample,i.result,c.verdict FROM trial_items i
        JOIN trials v ON v.id=i.trial JOIN batches b ON b.id=v.batch
        LEFT JOIN trial_checks c ON c.track=i.track AND c.trial=i.trial
        WHERE v.scope=? AND b.scope=? AND b.state!='已回退' AND v.state='完成'
        AND i.result IS NOT NULL AND coalesce(json_extract(i.result,'$.status'),'')!='未选中'
        ORDER BY i.trial DESC""",
        (scope, scope),
    ):
        if tid not in saved:
            saved[tid] = (trial, raw, result, verdict)
    return saved


def _evidence(saved, sample):
    if not saved:
        return {}, None
    trial, raw, encoded, verdict = saved
    frozen = json.loads(raw)
    if any(
        frozen.get(k) != sample[k]
        for k in ("identity", "track", "album", "sid", "local", "ids")
    ):
        return {}, None
    if verdict == "错误":
        return {}, "拒绝"
    result = json.loads(encoded)
    if (
        not sample["identity"]
        or result.get("pending")
        or result.get("status") in {"未选中", "文件身份已变化"}
    ):
        return {}, None
    return result, trial


def _album(db, trial, key, book):
    if not trial or not key:
        return
    row = db.execute(
        "SELECT songs,result FROM trial_albums WHERE trial=? AND album=?", (trial, key)
    ).fetchone()
    if row and row[1]:
        songs = json.loads(row[0])
        if songs == {str(t): s for t, s in book.groups[key].items()}:
            return dict(songs=songs, record=json.loads(row[1]))


def collect(db, scope):
    """在独立连接只读事务内提取当前缺项，评分移到数据库锁之外。"""
    db.execute("PRAGMA query_only=ON")
    if not db.in_transaction:
        db.execute("BEGIN")
    summary = enrichment.summary(db, scope, record=False)
    stats = Counter(
        total=summary["total"],
        pending=len(summary["songs"]),
        unknownFields=sum(summary["unknown"].values()),
    )
    samples = []
    albums = {}
    if not summary["songs"]:
        return samples, albums, stats
    book = album_match.Book(db, scope)
    history = _history(db, scope)
    saved = _trials(db, scope)
    identities = dict(
        db.execute(
            "SELECT id,identity FROM tracks WHERE scope=? AND review=0", (scope,)
        )
    )
    counts = Counter(identities.values())
    album_trials = {}
    credits = {}
    policy = {
        "multiAlbums": field_policy.multi_albums(db, scope),
        "levels": field_policy.current(db, scope),
    }
    for song in summary["songs"]:
        snap = enrichment.snapshot(db, scope, song["sid"])
        tid, local = snap["track"], snap["local"]
        identity = identities[tid]
        protected = (
            field_policy.ignored(policy)
            | set(local["manual"])
            | set(snap["locked"])
            | batch_store.ignored_fields(db, tid, snap["version"])
        )
        targets = [
            k
            for k in song["missing"]
            if k in matching.FIELDS
            and k in local["missing"]
            and not local.get(k)
            and k not in protected
        ]
        if targets and set(targets) <= field_policy.passive(local, policy):
            stats["optionalOnly"] += 1
            continue
        stats["excludedFields"] += len(song["missing"]) - len(targets)
        if not targets:
            stats["protected"] += 1
            continue
        if identity and counts[identity] > 1:
            stats["duplicate"] += 1
            continue
        ids = {
            src: identifiers.extract(json.loads(v))
            for src, v in db.execute(
                "SELECT source,value FROM observations WHERE track=? AND verified=1 AND source IN ('原曲','getSong','search3')",
                (tid,),
            )
        }
        version, raw, bid = history.get(tid, (None, None, None))
        old = json.loads(raw) if version == snap["version"] and raw else []
        if raw and version != snap["version"]:
            stats["stale"] += 1
        key = book.track.get(tid)
        sample = dict(
            track=tid,
            sid=song["sid"],
            identity=identity,
            album=key,
            local=local,
            targets=targets,
            old=old,
            reason="全库预评估",
            ids={k: v for k, v in ids.items() if v},
            reuse=book.select(snap, targets),
        )
        result, trial = _evidence(saved.get(tid), sample)
        if trial == "拒绝":
            stats["rejected"] += 1
            continue
        if old and bid:
            if bid not in credits:
                credits[bid] = evidence.credits(db, bid)
            evidence.apply(old, credits[bid])
        if trial:
            blocked = set(result.get("directory", {}).get("blocked", [])) & set(targets)
            if blocked:
                stats["excludedFields"] += len(blocked)
                sample["targets"] = [k for k in targets if k not in blocked]
                sample["reuse"] = {
                    k: v for k, v in sample["reuse"].items() if k not in blocked
                }
                if not sample["targets"]:
                    stats["protected"] += 1
                    continue
            stats["trialSongs"] += 1
            if key and trial > album_trials.get(key, 0):
                album_trials[key] = trial
        stats["batchSongs"] += int(bool(old))
        samples.append(dict(sample=sample, result=result))
    for key, trial in album_trials.items():
        if group := _album(db, trial, key, book):
            albums[key] = group
    stats["albumGroups"] = len(albums)
    return samples, albums, stats


def _groups(samples):
    # 用连通分量保留跨目录同专、跨专同目录的证据，避免留存全库的候选排名。
    links = defaultdict(list)
    for i, e in enumerate(samples):
        for kind, key in (
            ("album", e["sample"]["album"]),
            ("folder", e["result"].get("directory", {}).get("group")),
        ):
            if key:
                links[kind, key].append(i)
    neighbors = defaultdict(list)
    for indices in links.values():
        for i in indices[1:]:
            neighbors[indices[0]].append(i)
            neighbors[i].append(indices[0])
    seen = set()
    for start in range(len(samples)):
        if start in seen:
            continue
        stack = [start]
        component = []
        while stack:
            i = stack.pop()
            if i not in seen:
                seen.add(i)
                component.append(samples[i])
                stack.extend(neighbors[i])
        yield component


def _plan(entry, item):
    final = item["stages"][-1]
    result = entry["result"]
    sample = entry["sample"]
    diag = item["diagnostic"]
    if not final["reasons"]:
        return "无需补查"
    if diag.get("labelReview") or "目录证据冲突" in diag["tags"]:
        return "人工核对"
    if diag.get("resourcePending"):
        return "授权补取资源"
    if "byPrint" in result:
        return "人工核对" if result["byPrint"] else "重新检索"
    if (
        recognition.unique_ids(result if "ids" in result else sample)
        and "byId" not in result
    ):
        return "优先查询标识"
    if (
        sample["identity"]
        and 0
        < float(rules.number("duration", sample["local"].get("duration", "")) or 0)
        <= 86400
    ):
        return "建议新增指纹"
    return "重新检索"


def evaluate(samples, albums, stats):
    """只返回聚合计数。耗时按已有单次成功采集的实测均值外推。"""
    fields = defaultdict(Counter)
    plans = Counter()
    causes = Counter()
    stats = stats.copy()
    for k in ("full", "partial", "none", "covered", "missing"):
        stats[k] = 0
    costs = []
    for group in _groups(samples):
        relevant = {e["sample"]["album"] for e in group}
        views = validation._run(group, {k: albums[k] for k in relevant if k in albums})[
            "items"
        ]
        for entry, item in zip(group, views, strict=True):
            stage = item["stages"][-1]
            targets = set(item["targets"])
            have = targets & stage["values"].keys()
            if not targets or (targets - have) != stage["reasons"].keys():
                raise Failure(409, "selection_changed")
            stats["full" if have == targets else "partial" if have else "none"] += 1
            stats["missing"] += len(targets)
            stats["covered"] += len(have)
            for k in sorted(targets):
                fields[k]["missing"] += 1
                fields[k]["covered"] += int(k in have)
            causes.update(stage["reasons"].values())
            plans[_plan(entry, item)] += 1
            m = entry["result"].get("metrics", {})
            if (
                m.get("attempts") == m.get("generated") == 1
                and m.get("bytes", 0) > 0
                and m.get("ms", 0) > 0
            ):
                costs.append((m["bytes"], m["ms"]))
    stats["eligible"] = len(samples)
    stats["network"] = sum(
        plans[k] for k in ("建议新增指纹", "优先查询标识", "重新检索", "授权补取资源")
    )
    n = plans["建议新增指纹"]
    estimate = dict(samples=len(costs), bytes=None, seconds=None)
    if costs or not n:
        estimate.update(
            bytes=round(sum(b for b, _ in costs) * n / max(1, len(costs))),
            seconds=round(
                sum(ms for _, ms in costs) * n / max(1, len(costs)) / 1000, 1
            ),
        )
    return dict(
        version="0.4.34.2",
        writes=0,
        stats=stats,
        fields=fields,
        plans=plans,
        causes=causes,
        fingerprint=estimate,
    )
