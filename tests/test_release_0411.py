"""v0.4.11 仅使用隔离库、静音容器和模拟来源。"""

import asyncio
import io
import json
import shutil
import time
import wave
from types import SimpleNamespace

import httpx
import pytest
from test_release_042 import SONG
from test_release_043 import _legacy

from zmusic import (
    acoustid,
    album_match,
    catalog,
    fingerprint,
    health,
    identifiers,
    online,
    tags,
    trials,
    validation,
)
from zmusic.library import Library
from zmusic.settings import Failure
from zmusic.validation import Request

RID = "39dc4c87-723e-4ab8-b7a8-4b54703061ab"
REL = "bba963ef-d093-4b1c-a957-e3a7db39b4e7"


def service(folder):
    lib = Library(SimpleNamespace(store=SimpleNamespace(path=folder / "tmp.db")))
    return trials.Trials(online.Online(lib))


def cmd(action, **kw):
    return Request(action=action, scope="a", batch=1, trial=1, **kw)


def history(db):
    return {
        name: [tuple(r) for r in db.execute(f"SELECT * FROM {name}")]
        for name in (
            "tracks",
            "observations",
            "batches",
            "batch_items",
            "online_current",
            "online_events",
            "decisions",
            "field_locks",
            "review_log",
            "fill_diagnostics",
        )
    }


def test_upgrade_restore(tmp_path):
    c = catalog.Catalog(tmp_path)
    c.run(_legacy, 3)
    before = c.run(history)
    c.run(
        lambda db: db.executescript(
            "DROP TABLE trial_checks;DROP TABLE trial_items;DROP TABLE trial_albums;DROP TABLE trials;DROP TABLE recognition_cache;PRAGMA user_version=13;"
        )
    )
    assert c.run(history) == before
    backup = next(tmp_path.glob("library-*.bak"))
    c.run(validation.freeze, cmd("create"))
    c.run(c.maintain, "restore", backup.name)
    assert c.run(history) == before
    assert c.run(validation.command, cmd("list")) == []
    assert c.run(c.maintain, "check", "")["ok"]


def test_freeze_replay(tmp_path, monkeypatch):
    c = catalog.Catalog(tmp_path)
    c.run(_legacy, 347)
    c.run(lambda db: db.execute("UPDATE tracks SET identity='same' WHERE id<4"))
    c.run(lambda db: db.execute("UPDATE batch_items SET candidates='[]' WHERE track=4"))
    before = c.run(history)
    monkeypatch.setattr(httpx.AsyncClient, "send", lambda *a: pytest.fail("network"))
    c.run(validation.freeze, cmd("create"))
    view = c.run(validation.command, cmd("view"))
    assert len(view["items"]) == 50 and view["report"]["strata"]["无候选"] == 1
    assert view == c.run(validation.command, cmd("view"))
    assert "Happy" not in json.dumps(view["report"])
    assert view["report"]["rates"]["查询命中"] == [0, 0, None]
    with pytest.raises(Failure):
        c.run(validation.command, cmd("package"))
    with pytest.raises(Failure):
        c.run(validation.command, Request(action="view", scope="b", batch=1, trial=1))
    bundle = c.run(validation.command, cmd("package", consent=True))
    assert validation.replay(**bundle)["report"] == view["report"]
    assert c.run(history) == before


def test_album_isolation():
    songs = {
        str(i): dict(
            SONG,
            title=f"曲{i}",
            track=str(i),
            artist=f"演唱者{i}",
            discNumber=str(1 + i // 6),
        )
        for i in range(1, 11)
    }
    items = [dict(id="a", source="qq", title="首张", albumArtist="Various Artists")] + [
        dict(v, id=k) for k, v in songs.items()
    ]
    items[5]["duration"] = "201"
    old, new, log = validation.album_evidence(songs, {"items": [items]})
    assert not old and len(new) == 9 and "5" not in new
    assert log[0]["exceptions"] == {"5": "时长不一致"}
    assert new["6"][0]["orderAligned"] and new["6"][0]["discNumber"] == "2"
    items[2]["title"] += " Live"
    assert "2" not in album_match.compare(songs, items)


@pytest.mark.parametrize(
    "name",
    [
        "TXXX:MusicBrainz Track Id",
        "UFID:http://musicbrainz.org",
        "----:com.apple.iTunes:MusicBrainz Track Id",
        "MUSICBRAINZ_TRACKID",
    ],
)
def test_tags(name):
    assert identifiers.extract(
        {
            name: [RID.encode()],
            "Acoustid Id": REL,
            "TSRC": "US-ABC-22-12345",
            "musicbrainz_albumid": REL,
            "fingerprint": "private",
        }
    ) == dict(recording=RID, acoustid=REL, releaseId=REL, isrc="USABC2212345")
    assert not identifiers.extract(
        {"isrc": "bad", "recording": RID + " OR *", "acoustid": "secret"}
    )
    assert "rid:" in identifiers.expression({"recording": RID})


def recordings():
    return [
        {
            "id": RID,
            "score": 0.99,
            "recordings": [
                dict(
                    id=RID,
                    title="曲",
                    artists=[{"name": "甲"}],
                    duration=198,
                    isrcs=["USABC2212345"],
                    releasegroups=[
                        dict(
                            id="group",
                            releases=[
                                dict(
                                    id=k,
                                    title="首张",
                                    date={"year": 2003},
                                    mediums=[
                                        dict(position=1, tracks=[dict(position=2)])
                                    ],
                                )
                                for k in (RID, REL)
                            ],
                        )
                    ],
                )
            ],
        }
    ]


def test_ambiguity():
    assert not acoustid.candidates([])
    rows = acoustid.candidates(recordings())
    local = dict(SONG, title="曲", track="2")
    assert (
        len(rows) == 2
        and rows[0]["releaseGroup"] == "group"
        and rows[0]["track"] == "2"
    )
    assert all(r["rejected"] for r in trials.classify(local, rows, {}))
    assert [
        r["release"]
        for r in trials.classify(local, rows, {"releaseId": REL})
        if not r.get("rejected")
    ] == [REL]
    assert all(
        r["rejected"]
        for r in trials.classify(dict(local, title="曲 Live"), rows, {"releaseId": REL})
    )
    assert trials.classify(dict(SONG, title="曲"), rows[:1], {})[0]["rejected"]


def test_credentials(tmp_path, monkeypatch):
    app = service(tmp_path)

    async def run():
        async def send(method, app, user, params):
            if method == "user/request_link":
                return dict(
                    user=dict(
                        apikey="SecretUser",
                        link=dict(code="AB42-DEF1", expires="2099-01-01"),
                    )
                )
            assert method == "user/link_status"
            return dict(key=dict(state="approved"))

        monkeypatch.setattr(app.client, "_send", send)
        status = await app.execute(cmd("link", app_key="PrivateApp"))
        assert not status["enabled"] and status["code"] == "AB42-DEF1"
        assert (
            "SecretUser" not in json.dumps(status)
            and b"PrivateApp" not in (tmp_path / "acoustid.enc").read_bytes()
        )
        app.client.last = 0
        status = await app.execute(cmd("enable", version=status["version"]))
        assert status["enabled"]
        status = await app.execute(cmd("disable", version=status["version"]))
        with pytest.raises(Failure):
            await app.client.lookup(status["version"], trackid=RID)
        await app.execute(cmd("disconnect", version=status["version"]))
        assert not (tmp_path / "acoustid.enc").exists()

    asyncio.run(run())


def test_rate(tmp_path, monkeypatch):
    app = service(tmp_path)

    async def fail(*args):
        raise Failure(429, "source_rate")

    monkeypatch.setattr(app.client, "_send", fail)
    with pytest.raises(Failure):
        asyncio.run(app.client.request("lookup", "a", "b", {}))
    assert app.lib.catalog.run(health.read, "acoustid") >= 59


def test_queue_restart(tmp_path, monkeypatch):
    app = service(tmp_path)
    c = app.lib.catalog
    c.run(_legacy, 3)
    before = c.run(history)

    async def run():
        await app.execute(cmd("create"))
        with pytest.raises(Failure):
            await app.execute(cmd("start", selected=[1], ids=True))
        c.run(
            trials._transition,
            cmd("start", selected=[1, 2], ids=True, consent=True),
            "",
        )
        c.run(lambda db: db.execute("UPDATE trial_items SET result='{}' WHERE track=1"))
        restarted = service(tmp_path)
        assert (await restarted.execute(cmd("progress")))["state"] == "中断"
        await restarted.execute(cmd("resume"))
        await restarted.job
        assert (await restarted.execute(cmd("progress"))) == {
            "done": 3,
            "total": 3,
            "state": "完成",
        }
        v = await restarted.execute(cmd("judge", track=1, verdict="错误"))
        assert v["report"]["errors"] == [1]
        assert c.run(history) == before

    asyncio.run(run())


def test_cache(tmp_path):
    c = catalog.Catalog(tmp_path)
    c.run(trials._cache, "first", dict(status="无结果"))
    assert c.run(trials._cache, "first")["status"] == "无结果"
    assert c.run(trials._cache, "other") is None
    c.run(lambda db: db.execute("UPDATE recognition_cache SET expires=0"))
    assert c.run(trials._cache, "first") is None


def test_range_budget():
    stream = tags.Ranges(
        None,
        io.BytesIO(bytes(tags.BLOCK * 4)),
        tags.BLOCK * 4,
        [0],
        time.monotonic() + 5,
    )
    stream.limit = tags.BLOCK
    stream.read(tags.BLOCK)
    with pytest.raises(Failure):
        stream.read(1)
    assert stream.meter[0] == tags.BLOCK


@pytest.mark.skipif(not shutil.which("fpcalc"), reason="需要 fpcalc")
def test_real_decoder():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setparams((1, 2, 44100, 0, "NONE", ""))
        f.writeframes(bytes(44100 * 2 * 28))
    data = buf.getvalue()
    stream = tags.Ranges(None, io.BytesIO(data), len(data), [0], time.monotonic() + 10)
    assert asyncio.run(fingerprint.calculate(stream, "wav", 15))
    assert stream.meter[0] < len(data)
    bad = tags.Ranges(
        None, io.BytesIO(bytes(len(data))), len(data), [0], time.monotonic() + 10
    )
    with pytest.raises(Failure):
        asyncio.run(fingerprint.calculate(bad, "wav", 15))


def test_selected_only_and_cancel(tmp_path, monkeypatch):
    app = service(tmp_path)
    app.lib.catalog.run(_legacy, 3)
    calls = []

    async def run():
        wait = asyncio.Event()

        async def identify(cmd, opt, sample, result):
            calls.append(sample["track"])
            if sample["track"] == 3 and len(calls) == 2:
                wait.set()
                await asyncio.sleep(30)

        monkeypatch.setattr(app, "_identify", identify)
        await app.execute(cmd("create"))
        await app.execute(cmd("start", selected=[1, 3], ids=True, consent=True))
        await asyncio.wait_for(wait.wait(), 3)
        await app.execute(cmd("cancel"))
        assert (await app.execute(cmd("progress")))["state"] == "已取消"
        await app.execute(cmd("resume"))
        await app.job
        assert calls == [1, 3, 3]
        assert (await app.execute(cmd("view")))["items"][1]["status"] == "未选中"

    asyncio.run(run())


def test_lookup_identity_cache_and_full_duration(tmp_path, monkeypatch):
    app = service(tmp_path)
    app.lib.catalog.run(_legacy, 1)
    app.lib.catalog.run(lambda db: db.execute("UPDATE tracks SET identity='file'"))

    async def read(rt, scope, sample, opt, result, resolve_ids):
        result["metrics"].update(attempts=1, generated=1, bytes=123)
        return dict(duration=198, fingerprint="neverpersist")

    calls = []

    async def lookup(version, **query):
        assert query["duration"] == 198
        calls.append(version)
        return True, acoustid.candidates(recordings())

    monkeypatch.setattr(fingerprint, "account", lambda *a: None)
    monkeypatch.setattr(fingerprint, "read", read)
    monkeypatch.setattr(app.client, "lookup", lookup)
    monkeypatch.setattr(
        app.client, "status", lambda: dict(version="abc", enabled=True, tool=True)
    )

    async def run():
        for i in (1, 2):
            trial = (await app.execute(cmd("create")))["trial"]
            await app.execute(
                cmd("start", fingerprint=True, selected=[1], consent=True).model_copy(
                    update=dict(trial=trial)
                )
            )
            await app.job
            out = await app.execute(cmd("view").model_copy(update=dict(trial=trial)))
            assert out["state"] == "完成"
            stats = out["report"]["stats"]
            assert stats["queries" if i == 1 else "cache"] == 1
            assert "neverpersist" not in json.dumps(out)
            assert "neverpersist" not in json.dumps(
                await app.execute(
                    cmd("package", consent=True).model_copy(update=dict(trial=trial))
                )
            )
        assert len(calls) == 1

    asyncio.run(run())


def test_no_raw_export():
    raw = dict(
        url="https://example.org",
        cookie="secret",
        audio="bytes",
        fingerprint="fp",
        path="/music",
        nested=["C:\\music\\f.mp3"],
        app_key="secret",
        title="曲名",
    )
    assert validation._safe_export(raw) == dict(nested=[""], title="曲名")


def test_denied_key(tmp_path, monkeypatch):
    app = service(tmp_path)

    async def request(*a):
        return dict(key=dict(state="expired"))

    monkeypatch.setattr(app.client, "request", request)

    async def run():
        state = await app.execute(cmd("save", app_key="app", user_key="test"))
        result = await app.execute(cmd("enable", version=state["version"]))
        assert not result["enabled"] and result["approval"] == "expired"

    asyncio.run(run())


def test_no_full_download():
    def respond(req):
        assert req.headers["range"] == "bytes=0-65535"
        return httpx.Response(200, content=b"")

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        stream = tags.Ranges(
            client, "https://fixture.invalid", 200000, [0], time.monotonic() + 10
        )
        with pytest.raises(Failure) as exc:
            stream.read(1)
        assert exc.value.code == "invalid_range" and stream.meter[0] == 0


def test_tag_short_circuit(tmp_path, monkeypatch):
    app = service(tmp_path)

    async def lookup(version, **query):
        assert query == dict(trackid=RID)
        return True, acoustid.candidates(recordings())

    monkeypatch.setattr(app.client, "lookup", lookup)
    sample = dict(
        identity="file",
        local=dict(SONG, title="曲"),
        ids={"原曲": dict(acoustid=RID, releaseId=REL)},
    )
    result = dict(metrics={}, ids=sample["ids"])
    asyncio.run(
        app._identify(
            cmd("start"),
            dict(ids=True, fingerprint=True, seconds=120, mib=32, version="a"),
            sample,
            result,
        )
    )
    assert result["metrics"] == dict(identifiers=1)
    assert result["byId"] and "byPrint" not in result


def test_retry_preserves_cost_and_query_denominator(tmp_path, monkeypatch):
    app = service(tmp_path)
    app.lib.catalog.run(_legacy, 1)
    calls = []

    async def identify(cmd, opt, sample, result):
        calls.append(1)
        result["metrics"].update(attempts=1, generated=1, bytes=123, queries=1)
        if len(calls) == 1:
            raise Failure(429, "source_rate")
        result["metrics"]["hits"] = 1

    monkeypatch.setattr(app, "_identify", identify)

    async def run():
        await app.execute(cmd("create"))
        await app.execute(cmd("start", selected=[1], ids=True, consent=True))
        await app.job
        assert await app.execute(cmd("progress")) == dict(state="退避", done=0, total=1)
        assert (await app.execute(cmd("report")))["stats"]["bytes"] == 123
        await app.execute(cmd("resume"))
        await app.job
        report = await app.execute(cmd("report"))
        assert report["stats"]["bytes"] == 246
        assert report["rates"]["查询命中"] == [1, 1, 100]
        assert report["rates"]["指纹生成"] == [2, 2, 100]

    asyncio.run(run())


def test_manual_locks_are_excluded(tmp_path):
    from zmusic.enrichment import snapshot

    c = catalog.Catalog(tmp_path)
    c.run(_legacy, 1)

    def seed(db):
        db.execute("INSERT INTO field_locks VALUES(1,'year','1998')")
        db.execute(
            "INSERT INTO review_log(batch,track,field,decision,version,stamp) VALUES(1,1,'lyrics','忽略',?,1)",
            (snapshot(db, "a", "0")["version"],),
        )

    c.run(seed)
    before = c.run(history)
    c.run(validation.freeze, cmd("create"))
    view = c.run(validation.command, cmd("view"))
    assert view["items"][0]["targets"] == ["coverArt"]
    assert c.run(history) == before


def test_four_stages_and_local_envelope():
    songs = {str(i): dict(SONG, title=f"曲{i}", track=str(i)) for i in range(1, 11)}
    local = dict(songs["1"], missing=["year", "albumArtist"], manual=[])
    items = [dict(title="首张", source="qq", id="ALB", year="2003")] + [
        dict(v, id=k) for k, v in songs.items()
    ]
    items[2]["duration"] = "201"
    sample = dict(
        track=1,
        album="a",
        targets=local["missing"],
        old=[],
        ids={},
        reuse={},
        reason="无候选",
        local=local,
    )
    result = dict(
        status="发行确定",
        byPrint=[
            dict(
                songs["1"],
                id=RID,
                release=REL,
                source="acoustid",
                albumArtist="群星",
                via="print",
            )
        ],
    )
    bundle = dict(
        samples=[dict(sample=sample, result=result)],
        albums=dict(a=dict(songs=songs, record=dict(items=[items]))),
    )
    trial = validation.replay(**bundle)
    assert [s["added"] for s in trial["report"]["steps"]] == [0, 1, 0, 1]
    assert trial["report"]["rates"]["新增可靠候选"] == [2, 2, 100]
    assert trial == validation.replay(
        **json.loads(json.dumps(validation._safe_export(bundle)))
    )


def test_private_query_headers(tmp_path, monkeypatch):
    app = service(tmp_path)
    original = httpx.AsyncClient

    def handler(req):
        assert req.url.path == "/v2/lookup" and req.method == "POST"
        assert not req.url.query and req.headers["Acoustid-App-Key"] == "app"
        assert req.headers["Acoustid-User-Key"] == "private"
        assert b"duration=198" in req.content and b"fingerprint=sample" in req.content
        return httpx.Response(429, headers={"Retry-After": "123"})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
    )
    with pytest.raises(Failure) as exc:
        asyncio.run(
            app.client.request(
                "lookup", "app", "private", dict(duration=198, fingerprint="sample")
            )
        )
    assert exc.value.code == "source_rate"
    assert app.lib.catalog.run(health.read, "acoustid") >= 122
