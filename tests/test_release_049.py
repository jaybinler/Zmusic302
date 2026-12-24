"""v0.4.9 隔离验证。仅使用构造的字段、图片和模拟平台。"""

import asyncio
import io
import json
import sqlite3

import pytest
from PIL import Image
from test_release_042 import _service
from test_release_043 import _legacy, _original, _run
from test_release_048 import LOCAL, ROW, decide

from zmusic import (
    batch_store,
    diagnosis,
    domestic,
    enrichment,
    evidence,
    online,
    providers,
)
from zmusic.batch import BatchRequest
from zmusic.settings import Failure


def test_votes_require_independent_platforms():
    wrong = dict(ROW, source="mb", discNumber="3", albumArtist="乙")
    repeated = dict(ROW, id="other")
    assert "discNumber" not in decide(ROW, repeated, wrong)
    other = dict(ROW, source="netease")
    chosen = decide(ROW, other, wrong)
    assert chosen["albumArtist"]["corroborated"] == ["netease", "qq"]
    assert chosen["discNumber"]["discNumber"] == "2"
    assert "discNumber" not in decide(ROW, other, dict(wrong, year="2011"))
    assert "discNumber" not in decide(
        ROW, other, wrong, dict(ROW, id="fork", discNumber="3")
    )
    assert "discNumber" not in decide(ROW, wrong, dict(other, title="样本 Live"))


@pytest.mark.parametrize(
    "value,expected",
    [("CD 01", "1"), ("Disc02", "2"), ("CD1/2", "CD1/2"), ("CD0", "CD0")],
)
def test_disc_position(value, expected):
    assert (
        domestic._clean("netease", dict(ROW, discNumber=value))["discNumber"]
        == expected
    )


def _image(size, color, fmt):
    data = io.BytesIO()
    Image.new("RGB", (size, size), color).save(data, fmt)
    return providers._image(data.getvalue())


def test_image_identity():
    local = dict(LOCAL, missing=["coverArt"])
    a = dict(ROW, coverSource="qq", **_image(160, "red", "PNG"))
    b = dict(ROW, source="netease", coverSource="netease", **_image(500, "red", "JPEG"))
    assert decide(a, b, local=local)["coverArt"]["coverArea"] == 250000
    assert not decide(a, dict(b, **_image(500, "blue", "JPEG")), local=local)
    assert "coverPixels" not in batch_store._compact([a])


def test_synchronized_recording():
    local = dict(LOCAL, year="2011", missing=["lyrics", "year"])
    a = dict(ROW, lyrics="[00:02.00]校验样本")
    b = dict(a, source="lrc", lyrics="[00:02.000]校验样本")
    assert set(decide(a, b, local=local)) == {"lyrics"}
    assert not decide(a, dict(b, lyrics="[00:04.00]校验样本"), local=local)
    assert not decide(dict(a, lyrics="[09:00.00]校验样本"), local=local)
    assert not decide(dict(a, edition="Remix"), local=local)


def test_error_scope():
    errors = {"lrc": "timeout", "mb": "source_cooling", "qq": "source_rate"}
    assert set(diagnosis.relevant(errors, {"discNumber": "无字段候选"}, errors)) == {
        "mb",
        "qq",
    }
    assert set(diagnosis.relevant(errors, {"coverArt": "无字段候选"}, errors)) == {"qq"}
    assert not diagnosis.relevant(errors, {"albumArtist": "候选值不一致"}, errors)


def test_peer_credits(tmp_path):
    c = _service(tmp_path).library.catalog
    c.run(_legacy, 3)

    def flow(db):
        for i, (tid,) in enumerate(
            db.execute("SELECT track FROM batch_items ORDER BY track").fetchall()
        ):
            db.execute(
                "UPDATE batch_items SET candidates=? WHERE track=?",
                (
                    json.dumps(
                        [dict(ROW, id=str(i), release="r" if i < 2 else "other")]
                    ),
                    tid,
                ),
            )
        index = evidence.credits(db, 1)
        assert (
            evidence.apply([dict(ROW, albumArtist="")], index)[0]["albumArtist"] == "甲"
        )
        assert not evidence.apply([dict(ROW, albumArtist="", release="other")], index)[
            0
        ]["albumArtist"]
        db.execute(
            "UPDATE batch_items SET candidates=? WHERE track=(SELECT min(track) FROM batch_items)",
            (json.dumps([dict(ROW, albumArtist="乙")]),),
        )
        assert not evidence.credits(db, 1)

    c.run(flow)


@pytest.mark.parametrize("disable", [True, False])
def test_retry_and_preservation(tmp_path, monkeypatch, disable):
    app = _service(tmp_path)
    calls = []

    async def failing(src, query, timeout):
        calls.append(src)
        raise Failure(429, "source_rate")

    monkeypatch.setattr(providers, "fetch", failing)

    async def flow():
        await app.db(_legacy)
        before = await app.db(_original)
        config = online.Request(action="configure", source="qq", enabled=True)
        await app.db(enrichment.preferences, config)
        _, bid = await _run(app, search=True)
        req = BatchRequest(action="report", scope="a", batch=bid)
        report = await app.execute(req)
        d = report["diagnostics"]
        assert d["scheduled"] == 1 and d["sourceErrors"] == {"qq": {"source_rate": 1}}
        assert d["fieldReasons"]["coverArt"] and "Happy Loving" not in json.dumps(d)
        assert (await app.db(batch_store.claim)) is None
        snap = await app.db(enrichment.snapshot, "a", "0")
        assert set(snap["current"]) == {"year", "lyrics"}

        def ready(db):
            db.execute("UPDATE source_health SET until=0")
            db.execute("UPDATE batches SET ended=1 WHERE id=?", (bid,))
            db.execute("UPDATE fill_diagnostics SET due=1 WHERE batch=?", (bid,))

        await app.db(ready)
        if disable:
            await app.db(
                enrichment.preferences, config.model_copy(update={"enabled": False})
            )
        claimed = await app.db(batch_store.claim)
        if disable:
            assert not claimed
        else:
            scope, child = claimed
            app.online.cooldown.clear()
            await app._run(scope, child)
            assert calls == ["qq", "qq"]
            assert (await app.execute(req.model_copy(update={"batch": child})))[
                "diagnostics"
            ]["scheduled"] == 0
        assert not await app.db(batch_store.claim)
        assert (await app.db(enrichment.snapshot, "a", "0"))["current"] == snap[
            "current"
        ]
        assert await app.db(_original) == before

    asyncio.run(flow())


def test_migrate_11(tmp_path):
    c = _service(tmp_path).library.catalog
    c.run(_legacy)
    before = c.run(_original)
    c.run(
        lambda db: db.executescript(
            "DROP TABLE fill_diagnostics;PRAGMA user_version=11;"
        )
    )
    assert c.run(_original) == before
    saved = next(tmp_path.glob("library-*.bak"))
    with sqlite3.connect(saved) as old:
        assert old.execute("PRAGMA user_version").fetchone()[0] == 11
    c.run(c.maintain, "restore", saved.name)
    assert c.run(_original) == before and c.run(c.maintain, "check", "")["ok"]


def test_direct_album_lookup_before_search(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def lookup(src, query, timeout):
        calls.append((src, query))
        return [dict(id="ALB", title="首张", albumArtist="发行署名")]

    monkeypatch.setattr(providers, "fetch", lookup)

    async def flow():
        await app.db(_legacy)

        def add_target(db):
            db.execute(
                "UPDATE batch_items SET fields=?",
                (json.dumps(["albumArtist", "year"]),),
            )

        await app.db(add_target)
        await app.db(
            enrichment.preferences,
            online.Request(action="configure", source="qq", enabled=True),
        )
        before = await app.db(_original)
        _, bid = await _run(app, search=True)
        assert calls == [("qq", {"albumLookup": "ALB", "positions": False})]
        snap = await app.db(enrichment.snapshot, "a", "0")
        assert (
            snap["local"]["albumArtist"] == "发行署名"
            and snap["local"]["year"] == "2003"
        )
        assert await app.db(_original) == before
        assert (
            await app.execute(BatchRequest(action="rollback", scope="a", batch=bid))
        )["changed"] == 2

    asyncio.run(flow())


def test_archived_cd_and_bounded_reason():
    assert decide(dict(ROW, discNumber="Disc 02"))["discNumber"]["discNumber"] == "2"
    row = dict(ROW, coverError="external message")
    reasons = diagnosis.field_reasons([row], {"coverArt": "无字段候选"})
    assert reasons == {"coverArt": "封面获取或图片校验失败"}
