"""历史任务、重试保护和旧库兼容。"""

from contextlib import closing

import pytest
from test_release_0435 import disk  # noqa: F401
from test_release_0436 import _call, _finish, _start
from test_workspace import scan
from test_writeback import SCOPE, library  # noqa: F401

from zmusic import workspace
from zmusic.library import Command
from zmusic.settings import Failure
from zmusic.write_queue import Queue, Request


def listing(q, **filters):
    return q.service.library.catalog.run(
        workspace.query, Command(action="jobs", scope=SCOPE, **filters)
    )


def test_history(disk):  # noqa: F811
    q = Queue(disk.service)
    assert not listing(q)["items"] and not q.path.exists()
    job = _start(q, "write")["id"]
    assert listing(q, stage="active")["items"][0]["type"] == "writeJob"
    disk.mode = "timeout"
    _finish(q, False)
    stamp = disk.file.stat().st_mtime_ns
    disk.mode = ""
    new = _call(q, "retry", job=job)
    assert new["id"] != job and new["parent"] == job
    _finish(q)
    assert disk.file.stat().st_mtime_ns == stamp
    page = listing(q, source="write", stage="closed")
    assert [r["id"] for r in page["items"]] == [new["id"], job]
    assert not listing(q, source="sync")["items"]
    old = _call(q, "detail", job=job, result="failed")
    assert old["total"] == 1 and old["rows"][0]["detail"]
    assert old["ended"] >= old["started"] >= old["created"]
    assert not {"settings", "account", "scan"} & old.keys()
    with pytest.raises(Failure):
        _call(q, "retry", job=job)
    with pytest.raises(Failure):
        q.request(Request(scope="f" * 64, action="detail", job=job), "admin")


def test_legacy_pages(disk):  # noqa: F811
    q = Queue(disk.service)
    with closing(q._db()) as db, db:
        db.execute("DROP TABLE job_clock")
        db.executemany(
            "INSERT INTO jobs(scope,kind,state,target,skipped) VALUES(?,'write','done','nas',0)",
            [(SCOPE,)] * 51,
        )
        db.executemany(
            "INSERT INTO entries(job,track,state) VALUES(1,?,'failed')",
            [(n,) for n in range(51)],
        )
    assert listing(q, page=1)["items"][0]["id"] == 1
    info = _call(q, "detail", job=1, page=1, result="failed")
    assert info["total"] == 51 and len(info["rows"]) == 1 and info["created"] is None
    assert not _call(q, "detail", job=1, result="done")["total"]


def test_same_number_different_sources(disk):  # noqa: F811
    """任务号只在各自来源内唯一，过滤和取消不能串到同号扫描。"""
    q = Queue(disk.service)
    job = _start(q, "write")["id"]
    catalog = q.service.library.catalog
    assert catalog.run(scan, 1, SCOPE) == job
    assert {(r["type"], r["id"]) for r in listing(q)["items"]} == {
        ("scan", job),
        ("writeJob", job),
    }
    _call(q, "cancel", job=job)
    assert listing(q, stage="active")["items"][0]["type"] == "scan"
    assert listing(q, source="writeJob", stage="closed")["total"] == 1
    info = _call(q, "detail", job=job, result="cancelled")
    assert info["total"] == 1 and info["ended"] and not info["started"]
