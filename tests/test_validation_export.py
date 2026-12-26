"""使用隔离库和冻结样本验证导出与离线命令。"""

import json
import subprocess
import sys
from copy import deepcopy

import httpx
import pytest
from test_release_0411 import cmd, history
from test_release_043 import _legacy

from zmusic import __version__, catalog, trials, validation
from zmusic import validation_export as export
from zmusic.settings import Failure


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(httpx.AsyncClient, "send", lambda *a: pytest.fail("network"))
    monkeypatch.setenv("ZMUSIC_BUILD_COMMIT", "a" * 40)
    c = catalog.Catalog(tmp_path)
    c.run(_legacy, 3)
    c.run(validation.command, cmd("create", count=75))
    c.run(
        trials._transition,
        cmd("start", selected=[1, 2], consent=True, ids=True, fingerprint=True),
        "private-credential-version",
    )

    def finish(db):
        db.execute("UPDATE trials SET state='完成'")
        db.execute(
            """UPDATE trial_items SET result=? WHERE track IN (1,2)""",
            (json.dumps(dict(metrics=dict(ms=71, queries=1, cache=1))),),
        )

    c.run(finish)
    c.run(validation.command, cmd("judge", track=1, verdict="正确"))
    c.run(validation.command, cmd("judge", track=2, verdict="错误"))
    return c


def get_file(library):
    result = library.run(validation.command, cmd("analysis", consent=True))
    return json.loads(json.dumps(result, ensure_ascii=False))


def test_analysis_roundtrip(library):
    before = library.run(history)
    view = library.run(validation.command, cmd("view"))
    data = get_file(library)
    assert data["environment"]["appVersion"] == __version__
    assert data["environment"]["buildCommit"] == "a" * 40
    assert data["environment"]["algorithmVersion"] == view["report"]["algorithm"]
    assert data["sampling"]["requested"] == 75
    assert data["sampling"]["frozenWith"]["appVersion"] == __version__
    assert data["task"]["sampleCount"] == 3
    assert data["task"]["options"]["selected"] == [1, 2]
    assert data["task"]["options"]["useFingerprint"]
    assert data["summary"]["totalFields"] == view["report"]["stats"]["missing"]
    assert data["summary"]["actualWrites"] == 0
    assert data["report"] == view["report"]
    assert data["results"] == view["items"]
    assert data["report"]["rates"]["人工准确率"] == [1, 2, 50]
    assert [v["verdict"] for v in data["manualReviews"]] == ["正确", "错误", "未核对"]
    assert [v["track"] for v in data["regressionCases"]] == [2]
    result = export.offline(data, validation.replay)
    assert export.comparison(data, result)["identical"]
    assert library.run(history) == before


def test_consent_scope_and_redaction(library):
    for request, status in (
        (cmd("analysis"), 403),
        (cmd("analysis", consent=True).model_copy(update={"scope": "b"}), 404),
        (cmd("analysis", consent=True).model_copy(update={"batch": 2}), 404),
    ):
        with pytest.raises(Failure) as caught:
            library.run(validation.command, request)
        assert caught.value.status == status

    def inject(db):
        record = json.loads(
            db.execute("SELECT sample FROM trial_items WHERE track=1").fetchone()[0]
        )
        record["local"].update(
            path="/private/file",
            cookie="do-not-export",
            sid="do-not-export",
            fingerprint="do-not-export",
            authorization="do-not-export",
            apiKey="do-not-export",
            audio="do-not-export",
        )
        record["old"][0].update(
            url="https://example.org/do-not-export",
            coverPixels="do-not-export",
            nested=[dict(token="do-not-export"), "C:\\private\\file"],
        )
        record["reuse"]["coverArt"] = dict(
            source="library", coverArt="data:image/png;base64,do-not-export"
        )
        db.execute(
            "UPDATE trial_items SET sample=? WHERE track=1", (json.dumps(record),)
        )

    library.run(inject)
    data = get_file(library)
    text = json.dumps(data, ensure_ascii=False)
    for secret in (
        "do-not-export",
        "private",
        "第一行",
        "第二行",
        "data:image",
        "https://",
    ):
        assert secret not in text
    assert data["results"] == library.run(validation.command, cmd("view"))["items"]
    assert export.comparison(data, export.offline(data, validation.replay))["identical"]


def test_old_trials_and_legacy_input(library):
    library.run(lambda db: db.execute("UPDATE trials SET options='{}'"))
    data = get_file(library)
    assert data["sampling"]["requested"] is None
    assert data["sampling"]["frozenWith"] is None
    original = library.run(validation.package, cmd("view"))
    legacy = library.run(validation.command, cmd("package", consent=True))
    assert export.offline(original, validation.replay) == export.offline(
        legacy, validation.replay
    )
    assert (
        export.offline(original, validation.replay)["report"]["stats"]["checked"] == 0
    )


@pytest.mark.parametrize(
    "issue", ["schema", "duplicate", "missing", "foreign", "invalid"]
)
def test_invalid_inputs(library, issue):
    data = get_file(library)
    reviews = data["manualReviews"]
    if issue == "schema":
        data["schemaVersion"] = "9.0"
    elif issue == "duplicate":
        reviews.append(reviews[0])
    elif issue == "missing":
        reviews.pop()
    elif issue == "foreign":
        reviews[0]["track"] = 999
    else:
        reviews[0]["verdict"] = "未知"
    with pytest.raises(ValueError):
        export.offline(data, validation.replay)


def test_cli_comparison(library, tmp_path):
    path = tmp_path / "test.json"

    def run(data, *args, code=0):
        path.write_text(json.dumps(data), encoding="utf-8-sig")
        result = subprocess.run(
            [sys.executable, "-m", "zmusic.validation", str(path), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == code, result.stderr
        assert "Happy" not in result.stdout + result.stderr
        if code != 2:
            return json.loads(result.stdout)

    data = get_file(library)
    assert run(data) == data["report"]
    assert run(data, "--verify")["identical"]
    changed = deepcopy(data)
    values = changed["results"][0]["stages"][-1]["values"]
    values.pop("year")
    values.update(lyrics="old", album="old")
    assert run(changed) == data["report"]
    diff = run(changed, "--verify", code=1)
    assert diff == run(changed, "--compare")
    assert diff["fields"] == dict(added=1, lost=1, changed=1)
    assert diff["samples"][0]["changed"] == ["lyrics"]
    legacy = library.run(validation.package, cmd("view"))
    assert run(legacy)["count"] == 3
    run(legacy, "--verify", code=2)
    run({"unexpected": "Happy"}, code=2)


def test_joint_evidence_is_portable():
    from test_release_0417 import _album

    samples, albums = _album()
    group = albums["a"]
    group["record"]["peerEvidence"] = dict(
        version=2,
        complete=True,
        songs={t: s for t, s in group["songs"].items() if int(t) > 3},
    )
    for i, entry in enumerate(samples):
        entry["sample"]["identity"] = f"private-file-{i // 2}"
        entry["result"]["directory"] = dict(
            root="r",
            group="g",
            level=2,
            anchor=True,
            album="首张",
            artist="歌手",
            title=entry["sample"]["local"]["title"],
        )
    original = json.loads(json.dumps(dict(samples=samples, albums=albums)))
    data = export.analysis(
        dict(id=3, batch=7, stamp=1, state="完成", options="{}"),
        deepcopy(original),
        {},
        validation.replay,
    )
    assert "private-file" not in json.dumps(data)
    assert [r["sample"]["fileGroup"] for r in data["samples"]] == [1, 1, 2]
    decoded = json.loads(json.dumps(data))
    current = export.offline(decoded, validation.replay)
    assert export.comparison(decoded, current)["identical"]
    assert current == validation.replay(**original)


def test_protect_decisions_when_redacting(library):
    def inject(db):
        db.execute("""UPDATE trial_items SET sample=json_set(sample,
            '$.old[0].year', '2005', '$.old[0].title', '/private/file') WHERE track=1""")

    library.run(inject)
    # 两侧的歌手字段含完整路径。脱敏后缺少匹配依据，不能继续导出。
    library.run(
        lambda db: db.execute("""UPDATE trial_items SET sample=json_set(sample,
        '$.local.artist','/private/artist','$.old[0].artist','/private/artist',
        '$.old[1].artist','/private/artist') WHERE track=1""")
    )
    with pytest.raises(Failure) as caught:
        get_file(library)
    assert caught.value.code == "validation_export_mismatch"
