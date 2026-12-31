"""方案 C 的挂载隔离、权限变更与启动身份保护。"""

import os
import stat
from collections import Counter
from types import SimpleNamespace

import pytest

from zmusic import container_start as boot

APP = ["python", "-m", "zmusic"]
ROOTS = ("/music-source", "/music-write", "/music-copies")


def mounts():
    return boot._mounts(
        [
            r"11 1 8:1 /NAS\0401/music /music-source ro,relatime",
            r"12 1 8:1 /NAS\0401/music /music-write rw,relatime",
            r"13 1 8:1 /NAS\0401/music_bak /music-copies rw,relatime",
        ]
    )


def test_mount_boundary():
    rows = mounts()
    assert boot._validate(rows, *ROOTS) == 12
    assert str(rows[ROOTS[1]][2]) == "/NAS 1/music"
    for bad in (
        r"14 1 8:1 /other /music-source ro",
        r"14 1 8:1 /NAS\0401/music /music-write ro",
        r"14 1 8:1 /NAS\0401/music /music-copies rw",
        r"14 1 8:1 /NAS\0401/music/backup /music-copies rw",
        r"14 1 8:1 /NAS\0401/music/data /data rw",
    ):
        with pytest.raises(ValueError):
            boot._validate({**rows, **boot._mounts([bad])}, *ROOTS)
    with pytest.raises(ValueError):
        boot._validate(rows, ROOTS[0], "/data", ROOTS[2])
    with pytest.raises(ValueError):
        boot._validate({}, *ROOTS)


@pytest.mark.parametrize(
    "kind,mode,uid,gid,links,expected",
    [
        (stat.S_IFDIR, 0o755, 0, 0, 3, (10001, 0o775)),
        (stat.S_IFREG, 0o755, 0, 0, 1, (10001, 0o775)),
        (stat.S_IFREG, 0o644, 0, 0, 1, (10001, 0o664)),
        (stat.S_IFREG, 0o444, 10001, 10, 1, (10, 0o644)),
        (stat.S_IFREG, 0o644, 10001, 10, 1, None),
        (stat.S_IFDIR, 0o775, 0, 10001, 3, None),
        (stat.S_IFREG, 0o644, 0, 0, 2, None),
        (stat.S_IFREG, 0o4755, 0, 0, 1, None),
        (stat.S_IFLNK, 0o644, 0, 0, 1, None),
    ],
)
def test_modes(kind, mode, uid, gid, links, expected):
    meta = SimpleNamespace(st_mode=kind | mode, st_uid=uid, st_gid=gid, st_nlink=links)
    assert boot._new_mode(meta, 10001, 10001) == expected


@pytest.fixture
def launch(monkeypatch):
    events = []
    for key in (
        "ZMUSIC_AUTO_PERMISSIONS",
        "PUID",
        "PGID",
        "ZMUSIC_BACKUP_ROOT",
        "ZMUSIC_COPY_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)
    fake = SimpleNamespace(
        environ=os.environ,
        getuid=lambda: 0,
        getgid=lambda: 0,
        setgroups=lambda x: events.append(("groups", x)),
        setresuid=lambda *args: events.append(("uid", args)),
        setresgid=lambda *args: events.append(("gid", args)),
        getresuid=lambda: (10001,) * 3,
        getresgid=lambda: (10001,) * 3,
        getgroups=list,
        execvp=lambda cmd, args: events.append(("exec", args)),
    )
    monkeypatch.setattr(boot, "os", fake)
    monkeypatch.setattr(boot, "_no_privileges", lambda: events.append("guard"))
    monkeypatch.setattr(
        boot,
        "_status",
        lambda: {
            "NoNewPrivs": 1,
            "CapEff": 0 if ("uid", (10001,) * 3) in events else 0xC9,
        },
    )
    monkeypatch.setattr(boot, "_initialize", lambda ids: events.append(("init", ids)))
    return events


def test_start_opt_in(launch, monkeypatch):
    boot.main(APP)
    assert launch == [
        "guard",
        ("groups", []),
        ("gid", (10001,) * 3),
        ("uid", (10001,) * 3),
        ("exec", APP),
    ]
    launch.clear()
    monkeypatch.setenv("ZMUSIC_AUTO_PERMISSIONS", "1")
    boot.main(APP)
    assert launch[1] == ("init", (10001, 10001)) and launch[-1] == ("exec", APP)
    launch.clear()
    boot.main(["python", "-c", "health"])
    assert launch[1] == ("groups", [])


@pytest.mark.parametrize(
    "problem", ["uid", "bad_flag", "cap", "groups", "not_root", "residual"]
)
def test_fail_closed(launch, monkeypatch, problem):
    monkeypatch.setenv("ZMUSIC_AUTO_PERMISSIONS", "1")
    if problem == "uid":
        monkeypatch.setenv("PUID", "0")
    if problem == "bad_flag":
        monkeypatch.setenv("ZMUSIC_AUTO_PERMISSIONS", "yes")
    if problem == "cap":
        monkeypatch.setattr(boot, "_status", lambda: {"CapEff": 1})
    if problem == "groups":
        monkeypatch.setattr(boot.os, "getgroups", lambda: [0])
    if problem == "not_root":
        monkeypatch.setattr(boot.os, "getuid", lambda: 10001)
    if problem == "residual":
        monkeypatch.setattr(boot, "_status", lambda: {"CapEff": 0xC9, "NoNewPrivs": 1})
    with pytest.raises((ValueError, RuntimeError)):
        boot.main(APP)
    assert ("exec", APP) not in launch


@pytest.mark.skipif(
    not os.path.exists("/proc/self/fdinfo"), reason="需要 Linux 目录描述符"
)
def test_walk(tmp_path, monkeypatch):
    album = tmp_path / "心电心"
    album.mkdir()
    for name in ("a.Mp3", "b.FlAc", "c.M4A", "d.LRC", "f.jpg"):
        (album / name).touch()
    (album / "link.mp3").symlink_to(album / "a.Mp3")
    (album / "copy.mp3").hardlink_to(album / "f.jpg")
    for name in ("music_bak", ".z302-work", "other"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "e.mp3").touch()
    repaired = []
    monkeypatch.setattr(
        boot,
        "_repair",
        lambda fd, *rest: repaired.append(
            os.path.basename(os.readlink(f"/proc/self/fd/{fd}"))
        ),
    )
    original = boot._mount_id
    with boot._open(tmp_path) as fd:
        mid = original(fd)
        monkeypatch.setattr(
            boot,
            "_mount_id",
            lambda n: (
                0
                if os.readlink(f"/proc/self/fd/{n}").endswith("/other")
                else original(n)
            ),
        )
        assert boot._walk(fd, mid, (10001, 10001), Counter())
    assert sorted(repaired) == sorted(["a.Mp3", "b.FlAc", "c.M4A", "d.LRC", "心电心"])


@pytest.mark.parametrize("case", ["ok", "acl", "changed", "recover", "stop"])
def test_repair_fd(monkeypatch, case):
    before = SimpleNamespace(
        st_uid=0, st_gid=0, st_mode=stat.S_IFREG | 0o755, st_nlink=1, st_ctime_ns=1
    )
    current = SimpleNamespace(**vars(before))
    if case == "changed":
        current.st_nlink = 2

    def group(fd, uid, gid):
        assert fd == 12 and uid == -1
        current.st_gid = gid

    def mode(fd, value):
        if case == "stop" or (case == "recover" and value != 0o755):
            raise PermissionError("test")
        current.st_mode = stat.S_IFREG | value

    fake = SimpleNamespace(
        fstat=lambda fd: current,
        fchmod=mode,
        fchown=group,
        listxattr=lambda fd: ["system.posix_acl_access"] if case == "acl" else [],
    )
    monkeypatch.setattr(boot, "os", fake)
    counts = Counter()
    if case in ("recover", "stop"):
        with pytest.raises(RuntimeError if case == "stop" else PermissionError):
            boot._repair(12, before, 10001, 10001, counts)
        assert current.st_gid == 0 and current.st_mode == before.st_mode
    else:
        boot._repair(12, before, 10001, 10001, counts)
        if case == "ok":
            assert current.st_gid == 10001 and current.st_mode == stat.S_IFREG | 0o775
            assert counts["修复文件"] == 1
        else:
            assert current.st_gid == 0 and counts["需复核"] == 1
