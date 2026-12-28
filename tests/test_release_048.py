"""v0.4.8 仅用隔离库、合成元数据与模拟来源验证自动补全。"""

import asyncio

import pytest
from test_release_042 import _service
from test_release_043 import _legacy, _original, _run

from zmusic import domestic, enrichment, matching, online, providers, rescore, workspace
from zmusic.batch import BatchRequest
from zmusic.library import Command
from zmusic.settings import Failure

LOCAL = dict(
    title="样本",
    artist="甲",
    album="专辑",
    duration="183",
    missing=["discNumber", "year", "albumArtist", "track"],
    manual=[],
)
ROW = dict(
    title="样本",
    artist="甲",
    album="专辑",
    duration="183",
    source="qq",
    id="a",
    release="r",
    discNumber="2",
    year="2010",
    albumArtist="甲",
    track="7",
)


def decide(*rows, mode="smart", local=LOCAL):
    return rescore.decide(local, rescore.rank(local, rows), local["missing"], mode)[0]


def test_field_independence():
    # v0.4.21 缺少本地碟号时，严格模式仍要求碟轨交叉佐证，其他字段独立采纳。
    assert set(decide(ROW, mode="strict")) == {"year", "albumArtist"}
    assert not decide(ROW, mode="strict", local=dict(LOCAL,discNumber="1"))
    assert set(decide(ROW)) == set(LOCAL["missing"])
    assert set(decide(ROW, dict(ROW, source="netease", year="2012"))) == {
        "discNumber",
        "albumArtist",
        "track",
    }
    assert "discNumber" not in decide(dict(ROW, discNumber=""))
    assert "albumArtist" not in decide(dict(ROW, albumArtist=""))
    assert "year" not in decide(ROW, local=dict(LOCAL, manual=["year"]))
    assert not decide(dict(ROW, duration=""))
    assert decide(dict(ROW, duration=""), mode="relaxed")


@pytest.mark.parametrize(
    "changes",
    [
        dict(title="样本 Live"),
        dict(edition="Remix"),
        dict(artist="乙"),
        dict(duration="186"),
        dict(album="合辑"),
    ],
)
def test_wrong_recording(changes):
    assert not decide(dict(ROW, **changes), mode="relaxed")


def test_replay_queue(tmp_path):
    app = _service(tmp_path)

    async def flow():
        await app.db(_legacy)
        before = await app.db(_original)
        _, bid = await _run(app)
        assert await app.db(_original) == before
        query = Command(action="inbox", scope="a")
        assert (await app.db(workspace.query, query))["total"] == 0
        assert (
            await app.db(workspace.query, query.model_copy(update={"queue": "待补查"}))
        )["total"] == 1
        result = await app.execute(BatchRequest(action="report", scope="a", batch=bid))
        assert result["activity"]["未联网"] == 1 and result["routes"] == {"待补查": 1}
        assert (await app.execute(BatchRequest(action="view", scope="a", batch=1)))[
            "counts"
        ] == {"已转交": 1}
        await app.execute(BatchRequest(action="rollback", scope="a", batch=bid))
        assert (await app.db(workspace.query, query))["total"] == 1

    asyncio.run(flow())


def test_explicit_search_and_token(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def fake(src, q, timeout):
        calls.append(src)
        return []

    monkeypatch.setattr(providers, "fetch", fake)

    async def flow():
        await app.db(_legacy)
        await app.db(
            enrichment.preferences,
            online.Request(action="configure", source="qq", enabled=True),
        )
        cmd = BatchRequest(action="rescore_preview", scope="a", batch=1)
        preview = await app.execute(cmd)
        with pytest.raises(Failure, match="selection_changed"):
            await app.execute(
                cmd.model_copy(
                    update={
                        "search": True,
                        "action": "rescore_start",
                        "token": preview["token"],
                    }
                )
            )
        assert not calls
        _, bid = await _run(app, search=True)
        assert calls == ["qq"]
        result = await app.execute(BatchRequest(action="report", scope="a", batch=bid))
        assert (
            result["activity"]["实际联网"] == 1 and result["activity"]["请求次数"] == 1
        )

    asyncio.run(flow())


def test_album_cache(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def lookup(*args):
        calls.append(args)
        return [
            dict(id="r", title="专辑", albumArtist="专辑署名"),
            dict(id="a", title="样本", track="3", discNumber="2"),
        ]

    monkeypatch.setattr(app.online, "_read", lookup)

    async def flow():
        cache = {}
        for i in ("a", "b"):
            row = matching.assess(LOCAL, dict(ROW, source="netease", id=i))
            for k in ("track", "discNumber", "albumArtist"):
                row.pop(k)
            await app.online._album_data(
                None, LOCAL, [row], {}, LOCAL["missing"], cache, {}
            )
            assert row["albumArtist"] == "专辑署名"
            assert row.get("track") == ("3" if i == "a" else None)
            assert row.get("discNumber") == ("2" if i == "a" else None)
        assert len(calls) == 1

    asyncio.run(flow())


def test_release_mismatch(monkeypatch):
    async def worker(src, q):
        return [dict(id="other", title="专辑")]

    monkeypatch.setattr(domestic, "_worker", worker)
    with pytest.raises(Failure, match="selection_changed"):
        asyncio.run(domestic.fetch("netease", {"albumLookup": "r"}, 5))


def test_v10_restore(tmp_path):
    app = _service(tmp_path)
    c = app.library.catalog
    c.run(_legacy)
    original = c.run(_original)
    c.run(
        lambda db: db.executescript(
            "DROP TABLE fill_metrics; DROP TABLE fill_modes; PRAGMA user_version=10;"
        )
    )
    assert c.run(_original) == original
    backups = list(tmp_path.glob("library-*.bak"))
    assert len(backups) == 1
    c.run(c.maintain, "restore", backups[0].name)
    assert c.run(_original) == original
    assert c.run(c.maintain, "check", "")["ok"]


def test_progressive_details(tmp_path, monkeypatch):
    app = _service(tmp_path)
    calls = []

    async def fake(cmd, src, q):
        calls.append(src)
        if isinstance(q, str):
            return [
                dict(title="样本", artist="甲", source="qq", id=str(i))
                for i in range(4)
            ]
        if q["id"] != "2":
            return [dict(ROW, id=q["id"], title="错误版本")]
        return [dict(ROW, id=q["id"])]

    monkeypatch.setattr(app.online, "_read", fake)

    async def flow():
        cmd = online.Request(action="search", scope="a", auto=True)
        rows, errors, _ = await app.online.candidates(
            cmd,
            {"local": LOCAL},
            {"qq": (True, 5), "mb": (True, 5)},
            batch=True,
            targets=["track"],
            mode="smart",
            albums={},
        )
        assert not errors and decide(*rows)["track"]["track"] == "7"
        assert calls == ["qq"] * 4

    asyncio.run(flow())


def test_retry_after_cooling(tmp_path, monkeypatch):
    app = _service(tmp_path)

    async def flow():
        await app.db(_legacy)
        for src in ("qq", "mb","caa"):
            await app.db(
                enrichment.preferences,
                online.Request(action="configure", source=src, enabled=True),
            )

        async def fake(cmd, src, q):
            if src == "mb":
                raise Failure(429, "source_cooling")
            return [
                dict(
                    ROW,
                    title="Happy Loving 0",
                    artist="甲",
                    album="首张",
                    duration="198",
                    discNumber="1",
                )
            ]

        monkeypatch.setattr(app.online, "_read", fake)
        opts = dict(scope="a", auto=True, fields=["coverArt"])
        preview = BatchRequest(action="preview", **opts)
        initial = await app.execute(preview)
        bid = (
            await app.execute(
                BatchRequest(action="start", token=initial["token"], **opts)
            )
        )["batch"]
        await app.job
        assert (await app.execute(BatchRequest(action="view", scope="a", batch=bid)))[
            "counts"
        ] == {"等待重试": 1}
        assert (await app.execute(preview))["pending"] == 1

    asyncio.run(flow())


def test_replay_respects_other_batch_ignore(tmp_path):
    app = _service(tmp_path)

    async def flow():
        await app.db(_legacy)

        def ignore(db):
            db.execute("""INSERT INTO review_log(batch,track,field,decision,version,stamp)
                SELECT batch,track,'year','忽略',version,1 FROM batch_items""")

        await app.db(ignore)
        result = await app.execute(
            BatchRequest(action="rescore_preview", scope="a", batch=1)
        )
        assert "year" not in result["fields"]

    asyncio.run(flow())
