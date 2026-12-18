"""仅供管理端使用的单账号密文，绑定上游，独立于配置及曲库备份。"""

import hashlib
import json
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import Field

from .settings import Failure, Model


class MusicAuth(Model):
    """临时账号和已保存凭据引用二选一，禁止混用。"""

    user: str = Field(default="", max_length=128, repr=False)
    password: str = Field(default="", max_length=256, repr=False)
    saved: str = Field(default="", max_length=64)

    def resolve(self, runtime):
        """仅在发起鉴权时取值，旧页面不能静默使用其他账号。"""
        if self.saved:
            if self.user or self.password:
                raise Failure(400, "invalid_input")
            return runtime.vault.read(runtime.cfg.server.upstream, self.saved)
        if not self.user.strip() or not self.password:
            raise Failure(400, "missing_auth")
        return self.user, self.password


class Vault:
    """在持久化目录保存独立随机密钥和带认证的密文，不缓存明文。"""

    def __init__(self, folder):
        self.key = Path(folder) / "music-account.key"
        self.file = Path(folder) / "music-account.enc"

    @staticmethod
    def _aad(origin):
        return ("zmusic:account:v1:" + origin).encode()

    @staticmethod
    def _load(path, limit):
        if path.is_symlink() or not path.is_file():
            raise Failure(409, "account_unreadable")
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        if not data or len(data) > limit:
            raise Failure(409, "account_unreadable")
        return data

    def _decrypt(self, origin, data):
        key = self._load(self.key, 32)
        if len(key) != 32 or len(data) < 28:
            raise Failure(409, "account_unreadable")
        try:
            plain = AESGCM(key).decrypt(data[:12], data[12:], self._aad(origin))
            user, password = json.loads(plain)
            return user, password
        except (InvalidTag, ValueError, TypeError):
            raise Failure(409, "account_unreadable") from None

    def status(self, origin):
        """只公开是否可用和密文版本，不向浏览器返回账号、密钥或密文。"""
        version = ""
        try:
            if not self.file.exists() and not self.file.is_symlink():
                return {"state": "empty", "version": ""}
            data = self._load(self.file, 8192)
            version = hashlib.sha256(data).hexdigest()
            self._decrypt(origin, data)
            return {"state": "ready", "version": version}
        except (Failure, OSError):
            return {"state": "broken", "version": version}

    def read(self, origin, version):
        """校验调用方看到的版本以及密文完整性，失败时禁止上游请求。"""
        try:
            data = self._load(self.file, 8192)
            if hashlib.sha256(data).hexdigest() != version:
                raise Failure(409, "account_changed")
            return self._decrypt(origin, data)
        except OSError:
            raise Failure(409, "account_unreadable") from None

    def change(self, origin, version, pair, replace):
        """按版本替换或清除凭据。replace 使用与配置相同的原子写入。"""
        status = self.status(origin)
        if version != status["version"]:
            raise Failure(409, "account_changed")
        try:
            if pair is None:
                self.file.unlink(missing_ok=True)
                self.key.unlink(missing_ok=True)
            else:
                if status["state"] == "broken" or self.key.is_symlink():
                    raise Failure(409, "account_unreadable")
                if status["state"] == "empty":
                    key = AESGCM.generate_key(bit_length=256)
                    replace(self.key, key)
                else:
                    key = self._load(self.key, 32)
                nonce = os.urandom(12)
                ciphertext = AESGCM(key).encrypt(
                    nonce, json.dumps(pair).encode(), self._aad(origin)
                )
                replace(self.file, nonce + ciphertext)
        except (OSError, ValueError):
            raise Failure(500, "account_write_failed") from None
        return self.status(origin)
