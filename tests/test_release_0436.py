"""正式队列使用本地临时音乐文件与内存云盘，覆盖重启、恢复与清理。"""

from pathlib import Path

import pytest
from test_release_0435 import disk  # noqa: F401
from test_writeback import SCOPE, edit, library, scan  # noqa: F401

from zmusic import original_store, settings
from zmusic.settings import Failure
from zmusic.write_queue import Queue, Request


def _call(q, action, **kw):
    return q.request(Request(scope=SCOPE, action=action, **kw), "admin")


def _plan(q, kind, target="both"):
    page = scan(q.service)
    return _call(
        q, "preview", session=page["session"], whole=True, kind=kind, target=target
    )


def _start(q, kind, target="both"):
    plan = _plan(q, kind, target)
    return _call(
        q, "start", ticket=plan["ticket"], confirm="清理备份" if kind == "clean" else ""
    )


def _finish(q, success=True):
    assert q.step()
    assert not q.step()
    result = _call(q, "status")
    assert result["counts"] == {("done" if success else "failed"): 1}, result["rows"]
    return result


def test_migrate(monkeypatch):
    monkeypatch.setenv("ZMUSIC_115_SYNC", "1")
    cfg = settings.load(Path("config.example.yaml"))
    assert cfg.sync_115
    saved = cfg.model_dump()
    saved["sync_115"] = False
    assert not settings.sync_enabled(settings.Settings.model_validate(saved))


def test_pause_restart(disk):  # noqa: F811
    q = Queue(disk.service)
    job = _start(q, "write")["id"]
    _call(q, "pause", job=job)
    q = Queue(disk.service)
    assert not q.step() and not disk.uploads
    _call(q, "resume", job=job)
    _finish(q)
    assert disk.uploads == 1
    assert not Queue(disk.service).step()


def test_cancel(disk):  # noqa: F811
    q = Queue(disk.service)
    job = _start(q, "write")["id"]
    assert _call(q, "cancel", job=job)["counts"] == {"cancelled": 1}
    assert not q.step() and not disk.uploads


def test_restart_retry(disk):  # noqa: F811
    q = Queue(disk.service)
    disk.mode = "timeout"
    job = _start(q, "write")["id"]
    _finish(q, False)
    stamp = disk.file.stat().st_mtime_ns
    disk.mode = ""
    q = Queue(disk.service)
    _call(q, "retry", job=job)
    _finish(q)
    assert disk.uploads == 1 and disk.file.stat().st_mtime_ns == stamp


@pytest.mark.parametrize("target", ["nas", "cloud", "both"])
def test_restore(disk, target):  # noqa: F811
    old = original_store._hash(disk.file)
    disk.add(1, disk.file.name, disk.file)
    disk.run()
    new = original_store._hash(disk.file)
    assert new != old
    q = Queue(disk.service)
    _start(q, "restore", target)
    _finish(q)
    assert original_store._hash(disk.file) == (new if target == "cloud" else old)
    assert disk.rows[1][0]["sha"] == (new if target == "nas" else old)
    assert disk.rows[disk.rows[0][1]["cid"]][0]["sha"] == old


@pytest.mark.parametrize("target", ["nas", "cloud", "both"])
def test_clean(disk, target):  # noqa: F811
    disk.add(1, disk.file.name, disk.file)
    disk.run()
    prior = disk.file.read_bytes()
    current = disk.rows[1][0].copy()
    q = Queue(disk.service)
    preview = _plan(q, "clean", target)
    with pytest.raises(Failure):
        _call(q, "start", ticket=preview["ticket"])
    assert (disk.out / disk.file.name).exists()
    _start(q, "clean", target)
    _finish(q)
    assert (disk.out / disk.file.name).exists() == (target == "cloud")
    assert bool(disk.rows[disk.rows[0][1]["cid"]]) == (target == "nas")
    assert disk.file.read_bytes() == prior and disk.rows[1] == [current]
    edit(disk.db, "genre", "音乐")
    assert "双端已同步" in disk.run()
    assert (disk.out / disk.file.name).exists()
    assert len(disk.rows[disk.rows[0][1]["cid"]]) == 1


def test_selection_change(disk):  # noqa: F811
    q = Queue(disk.service)
    _start(q, "write")
    edit(disk.db, "title", "外部修改")
    _finish(q, False)
    assert not disk.uploads and not list(disk.out.iterdir())


def test_switch_change(disk):  # noqa: F811
    q = Queue(disk.service)
    plan = _plan(q, "write")
    disk.service.library.rt.cfg.sync_115 = False
    with pytest.raises(Failure):
        _call(q, "start", ticket=plan["ticket"])
    assert not q.step()


def test_partial_failure_restart_and_skip(disk):  # noqa: F811
    from test_writeback import Edit, batch_store, catalog, enrichment

    from zmusic.storage import digest

    second = disk.file.with_name("second.flac")
    second.write_bytes(disk.file.read_bytes())
    db = disk.db
    db.run(
        catalog._put,
        SCOPE,
        "second",
        "getSong",
        {"title": "second", "artist": "artist", "album": "album"},
        digest("/Music/second.flac", str(second.stat().st_size)),
    )
    db.run(
        catalog._put,
        SCOPE,
        "third",
        "getSong",
        {"title": "missing"},
        digest("/Music/missing.flac", "123"),
    )
    state = db.run(enrichment.snapshot, SCOPE, "second")
    db.run(
        batch_store.manual,
        Edit(
            action="edit",
            scope=SCOPE,
            sid="second",
            version=state["version"],
            fields=["title"],
            value="第二首",
        ),
    )
    q = Queue(disk.service)
    job = _start(q, "write")
    assert job["skipped"] == 1 and job["counts"]["pending"] == 2
    edit(db, "title", "确认后更改")
    assert q.step()
    _call(q, "pause", job=job["id"])
    assert not q.step()
    q = Queue(disk.service)
    _call(q, "resume", job=job["id"])
    assert q.step() and not q.step()
    assert _call(q, "status")["counts"] == {"done": 1, "failed": 1}
    assert disk.uploads == 1 and (disk.out / second.name).is_file()
    assert not (disk.out / disk.file.name).exists()


def test_interrupted_write_before_sync(disk, monkeypatch):  # noqa: F811
    from unittest.mock import Mock

    from zmusic import drive_sync

    q = Queue(disk.service)
    _start(q, "write")
    with monkeypatch.context() as patch:
        patch.setattr(drive_sync, "run", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            q.step()
    stamp = disk.file.stat().st_mtime_ns
    assert _call(q, "status")["counts"] == {"working": 1}
    _finish(Queue(disk.service))
    assert disk.uploads == 1 and disk.file.stat().st_mtime_ns == stamp


def test_clean_foreign_session_and_tamper(disk):  # noqa: F811
    disk.add(1, disk.file.name, disk.file)
    disk.run()
    q = Queue(disk.service)
    plan = _plan(q, "clean")
    with pytest.raises(Failure):
        q.request(
            Request(
                scope=SCOPE, action="start", ticket=plan["ticket"], confirm="清理备份"
            ),
            "another",
        )
    _start(q, "clean")
    bak = disk.out / disk.file.name
    bak.write_bytes(b"changed")
    _finish(q, False)
    assert bak.read_bytes() == b"changed"
    assert disk.rows[disk.rows[0][1]["cid"]]


def test_out_of_space(disk, monkeypatch):  # noqa: F811
    from unittest.mock import Mock

    q = Queue(disk.service)
    _start(q, "write")
    monkeypatch.setattr(
        original_store, "ensure_space", Mock(side_effect=Failure(409, "空间不足"))
    )
    assert "空间不足" in _finish(q, False)["rows"][0]["detail"]
    assert not disk.uploads and not list(disk.out.iterdir())


def test_disabled_while_running(disk):  # noqa: F811
    q = Queue(disk.service)
    job = _start(q, "write")
    disk.service.library.rt.cfg.sync_115 = False
    assert not q.step()
    status = _call(q, "status")
    assert status["state"] == "paused" and "设置" in status["error"]
    assert not disk.uploads and not list(disk.out.iterdir())
    disk.service.library.rt.cfg.sync_115 = True
    _call(q, "resume", job=job["id"])
    _finish(q)


def test_disable_between_nas_and_cloud(disk, monkeypatch):  # noqa: F811
    previous = original_store.execute

    def change(*args, **kwargs):
        result = previous(*args, **kwargs)
        disk.service.library.rt.cfg.sync_115 = False
        return result

    monkeypatch.setattr(original_store, "execute", change)
    assert "同步已关闭" in disk.run()
    assert disk.uploads == 0 and (disk.out / disk.file.name).exists()
