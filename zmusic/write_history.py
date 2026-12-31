"""原文件队列的历史查询与重试，旧数据库缺失的时间保持为空。"""

import time
from pathlib import Path

from .drive_check import require

SCHEMA = """
CREATE TABLE IF NOT EXISTS directory_parts(
 job INTEGER,track INTEGER,part INTEGER,PRIMARY KEY(job,track));
CREATE INDEX IF NOT EXISTS directory_order ON directory_parts(job,part,track);
CREATE TABLE IF NOT EXISTS directory_stats(
 job INTEGER PRIMARY KEY,requests INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS write_wait(
 job INTEGER PRIMARY KEY, until REAL, reason TEXT, attempts INTEGER, automatic INTEGER);
CREATE TABLE IF NOT EXISTS job_clock(
 job INTEGER PRIMARY KEY, created REAL, started REAL, ended REAL,
 parent INTEGER, original INTEGER);
CREATE INDEX IF NOT EXISTS job_scope ON jobs(scope,id);
"""


def record(db, job, parent=None, original=None):
    """随队列提交记录创建时间和重试来源。"""
    db.execute(
        "INSERT INTO job_clock(job,created,parent,original) VALUES(?,?,?,?)",
        (job, time.time(), parent, original),
    )


def retry(db, job, settings):
    """保留失败现场，使用原切换标识仅续跑未被后续任务触及的失败项。"""
    require(
        job["state"] == "done"
        and job["kind"] != "clean"
        and job["settings"] == settings,
        "请重新扫描并预览",
    )
    require(
        not db.execute(
            "SELECT 1 FROM jobs WHERE state IN ('running','paused')"
        ).fetchone(),
        "已有任务进行中",
    )
    source = job["id"]
    require(
        db.execute(
            "SELECT 1 FROM entries WHERE job=? AND state='failed'", (source,)
        ).fetchone(),
        "没有失败项",
    )
    require(
        not db.execute(
            """SELECT 1 FROM entries old JOIN jobs j ON j.scope=? AND j.id>old.job
        JOIN entries e ON e.job=j.id AND e.track=old.track AND e.state!='skipped'
        WHERE old.job=? AND old.state='failed' LIMIT 1""",
            (job["scope"], source),
        ).fetchone(),
        "失败曲目已有后续任务，请重新扫描并预览",
    )
    new = db.execute(
        """INSERT INTO jobs(scope,kind,target,state,settings,account,scan,skipped)
        SELECT scope,kind,target,'running',settings,account,scan,0 FROM jobs WHERE id=?""",
        (source,),
    ).lastrowid
    record(db, new, source, job["original"] or source)
    db.execute(
        """INSERT INTO entries SELECT ?,track,title,sid,token,proof,'pending',''
        FROM entries WHERE job=? AND state='failed'""",
        (new, source),
    )

    db.execute(
        """INSERT INTO directory_parts
        SELECT ?,p.track,p.part FROM directory_parts p JOIN entries e ON e.job=? AND e.track=p.track
        WHERE p.job=?""",
        (new, new, source),
    )


def _partial(db, job, *, attached=False):
    table = "wr.entries" if attached else "entries"
    return db.execute(
        f"SELECT count(*) FROM {table} WHERE job=? AND state='done' AND detail LIKE '%部分字段已写入%'",
        (job,),
    ).fetchone()[0]


def progress(db, job):
    """只返回目录批次数和已结束批次数，隐藏真实目录。"""
    total, finished = db.execute(
        """SELECT COUNT(*), COALESCE(SUM(complete),0) FROM (
        SELECT p.part, MIN(e.state NOT IN ('pending','working')) AS complete
        FROM directory_parts p JOIN entries e ON e.job=p.job AND e.track=p.track
        WHERE p.job=? GROUP BY p.part)""",
        (job,),
    ).fetchone()
    row = db.execute(
        "SELECT requests FROM directory_stats WHERE job=?", (job,)
    ).fetchone()
    return {
        "partial": _partial(db, job),
        "parts": total,
        "finishedParts": finished,
        "apiRequests": row[0] if row else 0,
    }


def job_row(db, scope, job=0):
    """按分区读取指定任务，未指定编号时仅查最近一次。"""
    row = db.execute(
        """SELECT j.*,c.created,c.started,c.ended,c.parent,c.original
        FROM jobs j LEFT JOIN job_clock c ON c.job=j.id
        WHERE j.scope=? AND (?=0 OR j.id=?) ORDER BY j.id DESC LIMIT 1""",
        (scope, job, job),
    ).fetchone()
    require(not job or row, "任务不存在或分区已切换")
    return row


def details(db, job, cmd):
    """仅返回当前页曲目展示字段，禁止暴露凭证、文件证明及内部标识。"""
    args = (job["id"], cmd.result, cmd.result)
    where = " FROM entries WHERE job=? AND (?='' OR state=?)"
    return {
        "total": db.execute("SELECT count(*)" + where, args).fetchone()[0],
        "rows": [
            dict(r)
            for r in db.execute(
                "SELECT track,title,state,detail"
                + where
                + " ORDER BY track LIMIT 50 OFFSET ?",
                (*args, cmd.page * 50),
            )
        ],
    }


def attach(db):
    """将同一数据目录下的队列只用于本次资料库任务查询。"""
    name = db.execute("PRAGMA database_list").fetchone()[2]
    if not name:
        return ""
    path = Path(name).with_name("write-queue.db")
    if path.is_symlink() or not path.is_file():
        return ""
    if not any(r[1] == "wr" for r in db.execute("PRAGMA database_list")):
        db.execute("ATTACH DATABASE ? AS wr", (path.as_uri() + "?mode=ro",))
    tables = {
        r[0] for r in db.execute("SELECT name FROM wr.sqlite_master WHERE type='table'")
    }
    if not {"jobs", "entries"} <= tables:
        return ""
    clock = (
        "LEFT JOIN wr.job_clock c ON c.job=j.id"
        if "job_clock" in tables
        else "LEFT JOIN (SELECT NULL created,NULL ended) c ON 1"
    )
    return f""" UNION ALL SELECT 'writeJob',j.id,j.kind,j.state,c.created,c.ended,0,NULL
        FROM wr.jobs j {clock} WHERE j.scope=?"""


def summary(db, item):
    """仅为已分页的任务统计曲目状态。"""
    target, skipped = db.execute(
        "SELECT target,skipped FROM wr.jobs WHERE id=?", (item["id"],)
    ).fetchone()
    counts = dict(
        db.execute(
            "SELECT state,count(*) FROM wr.entries WHERE job=? GROUP BY state",
            (item["id"],),
        )
    )
    counts.pop("skipped", None)
    item.update(
        partial=_partial(db, item["id"], attached=True),
        target=target,
        skipped=skipped,
        counts=counts,
    )
    if (
        item["state"] == "paused"
        and db.execute(
            "SELECT 1 FROM wr.sqlite_master WHERE type='table' AND name='write_wait'"
        ).fetchone()
    ):
        item.update(wait_info(db, item["id"], attached=True))


def wait_info(db, job, *, attached=False):
    """兼容旧任务，冷却时间按服务器 Unix 秒返回。"""
    table = "wr.write_wait" if attached else "write_wait"
    row = db.execute(
        f"SELECT until,reason,automatic FROM {table} WHERE job=?", (job,)
    ).fetchone()
    return (
        {"retryAt": row[0], "reason": row[1], "automatic": bool(row[2])} if row else {}
    )
