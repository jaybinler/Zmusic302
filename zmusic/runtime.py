"""共享运行状态与原子配置替换。"""

import asyncio
import os
import socket
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from . import __version__
from .credentials import Vault
from .settings import Failure, Settings, load
from .storage import Store, digest


def _replace(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except OSError:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _preflight(path):
    """使用临时目标演练备份和原子替换，不触碰正式配置内容。"""
    info = {
        "uid": getattr(os, "geteuid", lambda: "-")(),
        "gid": getattr(os, "getegid", lambda: "-")(),
    }
    code = "config_readonly"
    try:
        mounts = Path("/proc/self/mountinfo")
        if path.is_symlink() or (
            mounts.is_file()
            and any(
                line.split()[4] == str(path.absolute())
                for line in mounts.read_text(errors="replace").splitlines()
            )
        ):
            return {**info, "error": "config_mount"}
        folder = path.parent
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            probe = Path(temp) / "probe"
            probe.touch()
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
                source = Path(f.name)
            try:
                os.replace(source, probe)
            finally:
                source.unlink(missing_ok=True)
        code = "backup_readonly"
        backup = folder / "backups"
        if backup.is_symlink():
            return {**info, "error": code}
        backup.mkdir(exist_ok=True, mode=0o700)
        with tempfile.TemporaryFile(dir=backup) as f:
            f.write(b"probe")
            f.flush()
    except OSError:
        info["error"] = code
    return info


class Runtime:
    """两个监听器共享状态，每个请求只取一份配置快照。"""

    def __init__(self, path, folder):
        self.path = Path(path)
        self.cfg = load(self.path)
        self.running = self.cfg.server
        self.start = time.time()
        self.vault = Vault(folder)
        self.store = Store(folder)
        self.store.cleanup(self.cfg.log_days)
        self.locks = [asyncio.Lock() for _ in range(32)]
        self.generation = digest(self.path.read_bytes().hex())
        self.diagnostics = asyncio.Semaphore(2)
        self.changed = asyncio.Event()
        self.checking = set()

    def snapshot(self):
        """返回无凭据的管理配置和重启提示。"""
        return dict(
            account=self.vault.status(self.cfg.server.upstream),
            config=self.cfg.model_dump(),
            revision=self.generation,
            started=self.start,
            ports=[self.running.proxy_port, self.running.admin_port],
            version=__version__,
            permissions=_preflight(self.path),
            token_present=Path(self.cfg.tgtodrive.token_file).is_file(),
        )

    def save_account(self, version, pair):
        """仅更新音乐账号，避免普通配置修改或正在执行的扫描受影响。"""
        return self.vault.change(self.cfg.server.upstream, version, pair, _replace)

    def save(self, payload, revision):
        """乐观锁避免覆盖其他管理员或手工编辑，端口变更需重启。"""
        raw = self.path.read_bytes()
        if revision != self.generation or digest(raw.hex()) != revision:
            raise Failure(409, "config_changed")
        if not isinstance(payload, dict):
            raise Failure(400, "invalid_input")
        new = Settings.model_validate({"sync_115": self.cfg.sync_115, **payload})
        if new.tgtodrive.token_file != self.cfg.tgtodrive.token_file:
            raise Failure(400, "immutable_token_path")
        # Do not let a web session redirect administrator credentials to another machine.
        for now, old in [
            (new.tgtodrive.base_url, self.cfg.tgtodrive.base_url),
            (new.server.upstream, self.cfg.server.upstream),
        ]:
            if urlsplit(now).hostname != urlsplit(old).hostname:
                raise Failure(400, "edit_host_offline")
            if old.startswith("https:") and not now.startswith("https:"):
                raise Failure(400, "https_required")
        for port, active in (
            (new.server.proxy_port, self.running.proxy_port),
            (new.server.admin_port, self.running.admin_port),
        ):
            if port != active:
                try:
                    with socket.socket() as sock:
                        sock.bind(("0.0.0.0", port))
                except OSError:
                    raise Failure(409, "port_in_use") from None
        error = _preflight(self.path).get("error")
        if error:
            raise Failure(409, error)
        backup = self.path.parent / "backups"
        backup.mkdir(exist_ok=True)
        _replace(backup / f"{time.time_ns()}.yaml", raw)
        for old in sorted(backup.glob("*.yaml"))[:-10]:
            old.unlink()
        data = yaml.safe_dump(
            new.model_dump(), allow_unicode=True, sort_keys=False
        ).encode()
        if (new.mappings, new.cache, new.tgtodrive) != (
            self.cfg.mappings,
            self.cfg.cache,
            self.cfg.tgtodrive,
        ):
            self.store.clear("all")
        _replace(self.path, data)
        self.cfg = new
        self.store.next_cleanup = 0
        self.generation = digest(data.hex())
        self.store.checks.clear()
        self.store.playback_alerts.clear()
        self.store.art.clear()
        self.store.revision += 1
        self.changed.set()
        return self.snapshot()
