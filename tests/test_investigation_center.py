"""资料调查只读汇总与在线补全使用同一缺失口径。"""

import asyncio
from types import SimpleNamespace

import pytest
from test_release_043 import _legacy

from zmusic import catalog, enrichment, review
from zmusic.library import Command, Library
from zmusic.settings import Failure


def test_coverage_scope_and_read_only(tmp_path, monkeypatch):
    lib = Library(SimpleNamespace(store=SimpleNamespace(path=tmp_path / "tmp.db")))
    lib.catalog.run(_legacy, 2)
    lib.catalog.run(catalog._put, "b", "other", "getSong", {"title": "other"})
    monkeypatch.setattr(
        review, "_record", lambda *args: pytest.fail("不能记录修正批次")
    )

    def coverage(scope, **kwargs):
        return asyncio.run(
            lib.execute(Command(action="coverage", scope=scope, **kwargs))
        )

    def expected(db):
        db.execute("PRAGMA query_only=ON")
        stats = enrichment.summary(db, "a", record=False)
        return {key: stats[key] for key in ("total", "before", "after", "unknown")}

    stats = coverage("a")
    assert stats == lib.catalog.run(expected)
    assert stats["total"] == 2
    assert stats["before"]["coverArt"] == 2
    assert coverage("b")["total"] == 1
    assert coverage("c")["total"] == 0
    with pytest.raises(Failure):
        coverage("")
    for options in ({"ids": ["0"]}, {"latest": True}, {"tid": 1}):
        with pytest.raises(Failure):
            coverage("a", **options)
