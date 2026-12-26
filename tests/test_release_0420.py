"""全库预评估只读性、证据有效性和成本口径。"""

import asyncio
import copy
import json
import socket

import pytest
from test_release_0411 import cmd, service
from test_release_043 import _legacy

from zmusic import forecast, validation
from zmusic.settings import Failure


def _seed(db, n):
    _legacy(db, n)
    # 身份属于资料版本。补入测试身份后同步生成批次版本。
    from zmusic import enrichment

    for tid in range(1, n + 1):
        db.execute("UPDATE tracks SET identity=? WHERE id=?", (f"file-{tid}", tid))
        version = enrichment.snapshot(db, "a", str(tid - 1))["version"]
        db.execute("UPDATE batch_items SET version=? WHERE track=?", (version, tid))


def _run(app, scope="a"):
    return asyncio.run(app.execute(validation.Request(action="forecast", scope=scope)))


def _dump(db):
    return list(db.iterdump())


def test_whole_scope(tmp_path, monkeypatch):
    app = service(tmp_path)
    c = app.lib.catalog
    c.run(_seed, 120)
    before = c.run(_dump)

    def offline(*args, **kw):
        pytest.fail("unexpected network")

    async def check():
        with monkeypatch.context() as m:
            m.setattr(socket.socket, "connect", offline)
            m.setattr(socket, "getaddrinfo", offline)
            first = await app.execute(cmd("forecast"))
            assert first == await app.execute(cmd("forecast"))
            return first

    result = asyncio.run(check())
    assert result["writes"] == 0
    stats = result["stats"]
    assert stats["pending"] == stats["total"] == stats["eligible"] == 120
    assert (
        stats["covered"] == sum(v["covered"] for v in result["fields"].values()) == 240
    )
    assert stats["missing"] == stats["covered"] + sum(result["causes"].values()) == 600
    assert stats["partial"] == stats["batchSongs"] == 120
    assert sum(result["plans"].values()) == 120
    assert result["fingerprint"]["bytes"] is None
    assert all(
        t not in json.dumps(result)
        for t in ("Happy Loving", "file-", "sid", "ALB", "identity")
    )
    assert _run(app, "b")["stats"]["eligible"] == 0
    assert c.run(_dump) == before


@pytest.mark.parametrize(
    "case", ["stale", "rollback", "missing", "ignored", "duplicate", "manual"]
)
def test_exclusions(tmp_path, case):
    app = service(tmp_path)
    c = app.lib.catalog

    def setup(db):
        _seed(db, 2)
        if case == "stale":
            db.execute("UPDATE batch_items SET version='stale'")
        elif case == "rollback":
            db.execute("UPDATE batches SET state='已回退'")
        elif case == "missing":
            db.execute("DELETE FROM batch_items")
        elif case == "ignored":
            db.execute("""INSERT INTO review_log(batch,track,field,decision,version,stamp)
                SELECT batch,track,'year','保留现状',version,1 FROM batch_items""")
        elif case == "manual":
            db.execute("INSERT INTO field_locks VALUES(1,'year','2001')")
        else:
            db.execute("UPDATE tracks SET identity='duplicate'")

    c.run(setup)
    result = _run(app)
    stats = result["stats"]
    if case == "duplicate":
        assert stats["duplicate"] == 2 and stats["eligible"] == 0
    elif case in ("ignored", "manual"):
        assert stats["excludedFields"] == (2 if case == "ignored" else 1)
        assert result["fields"].get("year", {}).get("covered", 0) == (
            1 if case == "manual" else 0
        )
    else:
        assert stats["none"] == 2 and stats["covered"] == 0


def test_trial_costs_and_verdict(tmp_path):
    app = service(tmp_path)
    c = app.lib.catalog

    def setup(db):
        _seed(db, 5)
        validation.freeze(db, cmd("create"))
        db.execute("UPDATE trials SET state='完成'")
        result = dict(
            byPrint=[], metrics=dict(attempts=1, generated=1, bytes=3000000, ms=9000)
        )
        db.execute(
            "UPDATE trial_items SET result=? WHERE track IN (1,2,3)",
            (json.dumps(result),),
        )
        db.execute(
            "UPDATE trial_items SET sample=json_set(sample,'$.identity','old') WHERE track=2"
        )
        db.execute("INSERT INTO trial_checks VALUES(1,3,'错误')")

    c.run(setup)
    before = c.run(_dump)
    result = _run(app)
    assert result["stats"]["trialSongs"] == result["stats"]["rejected"] == 1
    assert result["stats"]["eligible"] == 4
    assert result["plans"]["建议新增指纹"] == 3
    assert result["fingerprint"] == dict(samples=1, bytes=9000000, seconds=27)
    assert c.run(_dump) == before


def test_components():
    def entry(album, folder):
        return dict(sample=dict(album=album), result=dict(directory=dict(group=folder)))

    rows = [
        entry("a", "1"),
        entry("b", "1"),
        entry("b", "2"),
        entry(None, None),
        entry(None, None),
    ]
    before = copy.deepcopy(rows)
    assert [len(g) for g in forecast._groups(rows)] == [3, 1, 1]
    assert rows == before


def test_busy_and_invalid(tmp_path):
    app = service(tmp_path)
    with pytest.raises(Failure, match="invalid_input"):
        _run(app, "")

    async def busy():
        async with app.forecast_lock:
            with pytest.raises(Failure, match="busy"):
                await app.execute(cmd("forecast"))

    asyncio.run(busy())
