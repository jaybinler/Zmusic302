"""验证中心只列当前分区的摘要，任务详情仍需原批次与分区。"""

import pytest
from test_release_043 import _legacy

from zmusic import catalog, validation
from zmusic.settings import Failure


def test_validation_history(tmp_path, monkeypatch):
    library = catalog.Catalog(tmp_path)

    def request(scope="a", **options):
        return library.run(
            validation.command,
            validation.Request(action="history", scope=scope, **options),
        )

    assert request() == {"batches": [], "tasks": [], "more": False}
    with pytest.raises(Failure):
        request("")

    def setup(db):
        _legacy(db, 3)
        db.executemany(
            "INSERT INTO batches(scope,state,stamp,options) VALUES(?,?,1,'{}')",
            [("b", "完成"), ("a", "已取消"), ("a", "运行中")],
        )
        validation.freeze(db, validation.Request(action="create", scope="a", batch=1))
        db.executemany(
            "INSERT INTO trials(scope,batch,state,stamp,options) VALUES(?,?,?,2,'{}')",
            [("a", 3, "完成")] * 20 + [("b", 2, "中断"), ("a", 2, "完成")],
        )

    library.run(setup)
    monkeypatch.setattr(
        validation, "replay", lambda *a, **kw: pytest.fail("列表不回放")
    )
    first = request()
    assert [b["id"] for b in first["batches"]] == [3, 1]
    assert [t["id"] for t in first["tasks"]] == list(range(21, 1, -1))
    assert first["more"]
    second = request(page=1)
    assert not second["more"]
    assert second["tasks"] == request(batch=1)["tasks"]
    (trial,) = second["tasks"]
    assert set(trial) == {"id", "batch", "state", "stamp", "count"}
    assert trial["count"] == 3 and trial["state"] == "已固定"
    assert not request(batch=2)["tasks"]
    assert [t["id"] for t in request("b")["tasks"]] == [22]
    with pytest.raises(Failure):
        library.run(
            validation.command,
            validation.Request(action="view", scope="b", batch=1, trial=1),
        )
