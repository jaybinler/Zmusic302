"""只持久化来源计数，原始查询和响应仅在本批次内短暂复用。"""

import json
from collections import Counter, OrderedDict, defaultdict
from contextvars import ContextVar
from copy import deepcopy

from . import providers

MIGRATION = """
BEGIN;
CREATE TABLE IF NOT EXISTS fill_stats(
 batch INTEGER, track INTEGER, counters TEXT NOT NULL,
 PRIMARY KEY(batch,track),FOREIGN KEY(batch,track) REFERENCES batch_items(batch,track) ON DELETE CASCADE);
PRAGMA user_version=15;
COMMIT;
"""
context = ContextVar("fill_stats", default=None)
COUNTERS = {"coverHits","hits", "misses", "failed", "cooling", "candidates", "calls"}


class ResponseCache:
    """按任务限额复用完全相同的查询，避免排名或封面更新污染其他曲目。"""

    def __init__(self):
        self.entries = OrderedDict()
        self.size = 0

    def __contains__(self, key):
        return key in self.entries

    def get(self, key):
        """命中时更新最近访问顺序并返回独立副本。"""
        if key not in self.entries:
            return None
        self.entries.move_to_end(key)
        return deepcopy(self.entries[key][0])

    def put(self, key, rows):
        """只存成功响应，限制为 128 项、最多约 8 MiB 序列化数据。"""
        size = len(json.dumps(rows, ensure_ascii=False).encode()) + len(key)
        if size > 2**21 or key in self.entries:
            return
        while self.entries and (len(self.entries) >= 128 or self.size + size > 2**23):
            self.size -= self.entries.popitem(last=False)[1][1]
        self.entries[key] = (deepcopy(rows), size)
        self.size += size


def count(src, kind, n=1):
    """只统计当前歌曲，管理端独立请求不影响批次。"""
    state = context.get()
    if state is not None:
        state[1][src][kind] += n


def record(db, item, rows):
    """将截断前候选与调用计数写在批次提交事务内。"""
    if "stats" not in item:
        return
    stats = item["stats"]
    for src, n in Counter(item.get("network", ())).items():
        stats[src]["calls"] = n
    for row in rows:
        src = row.get("source")
        if src in providers.SOURCES:
            stats[src]["candidates"] += 1
    db.execute(
        "INSERT OR REPLACE INTO fill_stats VALUES(?,?,?)",
        (item["batch"], item["track"], json.dumps(stats)),
    )


def aggregate(db, bid):
    """缺少新计数的旧记录独立列出，错误率只使用有测量数据的调用。"""
    totals = defaultdict(Counter)
    unknown = measured = 0
    for (raw,) in db.execute(
        """SELECT s.counters FROM batch_items i LEFT JOIN fill_stats s USING(batch,track)
        WHERE i.batch=? AND i.state NOT IN ('待执行','跳过','已取消')""",
        (bid,),
    ):
        if raw is None:
            unknown += 1
            continue
        measured += 1
        for src, values in json.loads(raw).items():
            if src in providers.SOURCES:
                totals[src].update(
                    {
                        k: v
                        for k, v in values.items()
                        if k in COUNTERS and type(v) is int
                    }
                )
    for values in totals.values():
        for rate, num, den in (
            ("cacheRate", values["hits"], values["hits"] + values["misses"]),
            ("errorRate", values["failed"], values["calls"]),
        ):
            values[rate] = round(100 * num / den, 2) if den else None
    return dict(measured=measured, unmeasured=unknown, platforms=totals)


def export(report, batch):
    """仅导出固定统计字段，排除样本、自由文本原因和资源正文。"""
    from . import __version__, matching

    data = {
        k: report[k]
        for k in (
            "policy",
            "completeness",
            "diagnostics",
            "activity",
            "routes",
            "sources",
            "evidence",
            "performance",
            "contributions",
            "outstanding",
            "queueFields",
        )
    }
    return dict(
        data,
        version=__version__,
        batch=batch,
        fields={
            k: v
            for k, v in report["effective"]["fields"].items()
            if k in matching.FIELDS
        },
        outcomes=report["effective"]["outcomes"],
    )
