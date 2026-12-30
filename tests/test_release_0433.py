"""模拟独立 115 会话，不读取部署凭据，不向真实网盘发请求。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from mutagen.mp3 import MP3

from zmusic import copy_tags
from zmusic import drive_trial as trial
from zmusic.settings import Failure


@pytest.fixture
def drive(monkeypatch):
    root = {"cid": "10", "pid": "0", "n": trial.FOLDER}
    sample = {
        "cid": "10",
        "fid": "20",
        "n": trial.FILE,
        "sha": trial.SHA.upper(),
        "s": str(len(trial.SAMPLE)),
    }
    state = SimpleNamespace(
        root=root,
        sample=sample,
        rows={0: [root], 10: [sample]},
        writes=[],
        uid=1,
        mode="",
    )

    async def auth(*_):
        return "cookie", state.uid

    async def request(client, method, url, **kwargs):
        assert client.headers["Cookie"] == "cookie"
        if method == "GET":
            assert url == trial.BASE
            parent = kwargs["params"]["cid"]
            rows = state.rows[parent]
            return {
                "state": True,
                "cid": str(parent),
                "offset": 0,
                "count": len(rows),
                "data": rows,
            }
        assert method == "POST" and url == trial.BASE + "/batch_rename"
        ((key, name),) = kwargs["data"].items()
        state.writes.append((key, name))
        if state.mode == "reject" or (
            state.mode == "restore" and len(state.writes) == 2
        ):
            return {"state": False, "errno": 99, "error": "secret"}
        if state.mode == "noop":
            return {"state": True}
        target = {"files_new_name[10]": root, "files_new_name[20]": sample}[key]
        target["n"] = name
        if state.mode == "swap":
            sample["fid"] = "30"
        if state.mode == "timeout":
            raise httpx.ReadTimeout("secret")
        return {"state": True}

    monkeypatch.setattr(trial.cloud, "_authorize", auth)
    monkeypatch.setattr(trial.cloud, "_json", request)
    monkeypatch.setattr(trial.asyncio, "sleep", AsyncMock())
    service = trial.Trial()
    state.cfg = SimpleNamespace(
        server=SimpleNamespace(timeout_seconds=10), tgtodrive=None, mappings=[]
    )

    def call(action="check", ticket="", session="user"):
        return asyncio.run(
            service.execute(
                state.cfg, trial.Command(action=action, ticket=ticket), session
            )
        )

    state.call = call
    return state


def test_sample(tmp_path):
    path = tmp_path / trial.FILE
    path.write_bytes(trial.SAMPLE)
    assert 3 < MP3(path).info.length < 4
    audio = copy_tags.audio_hash(path)
    path.rename(tmp_path / trial.ALT_FILE)
    renamed = tmp_path / trial.ALT_FILE
    assert renamed.read_bytes() == trial.SAMPLE
    copy_tags.write_copy(renamed, {"title": "标签验证"})
    assert copy_tags.read(renamed)[0]["title"] == "标签验证"
    assert renamed.read_bytes() != trial.SAMPLE
    assert copy_tags.audio_hash(renamed) == audio


@pytest.mark.parametrize(
    "action,key,temp,original",
    [
        ("file", 20, trial.ALT_FILE, trial.FILE),
        ("folder", 10, trial.ALT_FOLDER, trial.FOLDER),
    ],
)
@pytest.mark.parametrize("mode", ["", "timeout"])
def test_round_trip(drive, action, key, temp, original, mode):
    ticket = drive.call()["ticket"]
    assert not drive.writes
    drive.mode = mode
    report = drive.call(action, ticket)
    assert report["renamed"] and report["restored"]
    assert drive.writes == [
        (f"files_new_name[{key}]", name) for name in (temp, original)
    ]
    with pytest.raises(Failure):
        drive.call(action, ticket)


@pytest.mark.parametrize(
    "case",
    [
        "uid",
        "session",
        "extra",
        "collision",
        "sha",
        "size",
        "fid",
        "parent",
        "mapping",
        "expired",
    ],
)
def test_guard(drive, case, monkeypatch):
    ticket = drive.call()["ticket"]
    if case == "uid":
        drive.uid = 2
    if case == "extra":
        drive.rows[10].append({"n": "private"})
    if case == "collision":
        drive.rows[0].append({"n": trial.ALT_FOLDER})
    if case == "mapping":
        drive.cfg.mappings = [
            SimpleNamespace(remote_115_dir="/" + trial.FOLDER + "/music")
        ]
    if case == "expired":
        monkeypatch.setattr(
            trial, "time", SimpleNamespace(monotonic=lambda: float("inf"))
        )
    for name, key in [("sha", "sha"), ("size", "s"), ("fid", "fid"), ("parent", "cid")]:
        if case == name:
            drive.sample[key] = "999"
    with pytest.raises(Failure):
        drive.call("file", ticket, "other" if case == "session" else "user")
    assert not drive.writes


@pytest.mark.parametrize("mode", ["swap", "reject", "noop", "restore"])
def test_unconfirmed(drive, mode):
    drive.mode = mode
    report = drive.call("file", drive.call()["ticket"])
    assert report["renamed"] == (mode == "restore")
    assert not report["restored"] and "secret" not in str(report)
    assert len(drive.writes) == (2 if mode == "restore" else 1)
