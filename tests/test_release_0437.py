"""只读预检、旧挂载兼容和所选范围约束。"""

import pytest
from test_release_0435 import disk  # noqa: F401
from test_writeback import SCOPE, library, scan  # noqa: F401

from zmusic import originals, writeback
from zmusic.settings import Failure
from zmusic.write_queue import Queue, Request


def test_check_is_read_only(disk):  # noqa: F811
    service = disk.service
    original = disk.file.read_bytes()
    page = scan(service)
    assert page["writable"] and page["backupReady"]
    row = page["rows"][0]
    cmd = originals.Command(
        action="check",
        track=row["id"],
        token=row["token"],
        scope=SCOPE,
        session=page["session"],
    )
    result = originals.execute(service, cmd, "admin")
    assert "ticket" not in result and not service.pending and not disk.uploads
    assert disk.file.read_bytes() == original and not list(disk.out.iterdir())
    with pytest.raises(Failure):
        originals.execute(
            service, cmd.model_copy(update={"ticket": "invalid"}), "admin"
        )


def test_removed_commands_and_legacy_mount(disk, monkeypatch):  # noqa: F811
    for action in ("copy", "probe"):
        with pytest.raises(ValueError):
            writeback.Request(action=action, scope=SCOPE)
    monkeypatch.setenv("ZMUSIC_BACKUP_ROOT", str(disk.out))
    monkeypatch.setenv("ZMUSIC_COPY_ROOT", str(disk.file.parent))
    assert scan(disk.service)["writable"]
    assert "双端已同步" in disk.run()


def test_exact_selection(disk):  # noqa: F811
    page = scan(disk.service)
    q = Queue(disk.service)
    track = page["rows"][0]["id"]
    cmd = Request(
        scope=SCOPE, session=page["session"], action="preview", tracks=[track, track]
    )
    for tracks in ([], [track, 999999]):
        with pytest.raises(Failure):
            q.request(cmd.model_copy(update={"tracks": tracks}), "admin")
    plan = q.request(cmd, "admin")
    assert plan["tracks"] == [track] and plan["count"] == 1
    scan(disk.service)
    with pytest.raises(Failure):
        q.request(Request(scope=SCOPE, action="start", ticket=plan["ticket"]), "admin")
    assert not q.step() and not disk.uploads
