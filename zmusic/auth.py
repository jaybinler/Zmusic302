"""内网管理认证，初始化码只保存在 NAS 本地。"""

import asyncio
import hashlib
import secrets
import time
from collections import deque

from .settings import Failure


def _hash(password, salt):
    return hashlib.scrypt(
        password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=67108864
    )


class Auth:
    """独立于 Subsonic 的短期会话。重启使所有管理会话失效。"""

    def __init__(self, store):
        self.db = store.db
        self.path = store.path.parent / "bootstrap.txt"
        self.sessions = {}
        self.failures = deque()
        self.lock = asyncio.Lock()
        if self.pending():
            if not self.path.exists():
                self.path.touch(mode=0o600, exist_ok=False)
            self.path.write_text(secrets.token_urlsafe(24), encoding="ascii")
        else:
            self.path.unlink(missing_ok=True)

    def pending(self):
        """判断是否尚未设置管理员。"""
        return self.db.execute("SELECT 1 FROM admin").fetchone() is None

    def valid(self, token):
        """验证内存会话有效期。"""
        return self.sessions.get(token, 0) > time.monotonic()

    async def login(self, user, password, code="", change=None):
        """限制尝试频率，修改密码时注销所有旧会话。"""
        if self.lock.locked():
            raise Failure(429, "slow_down")
        async with self.lock:
            now = time.monotonic()
            while self.failures and self.failures[0] < now - 60:
                self.failures.popleft()
            if len(self.failures) >= 8:
                raise Failure(429, "slow_down")
            self.failures.append(now)
            old = self.db.execute("SELECT * FROM admin").fetchone()
            if old:
                test = await asyncio.to_thread(_hash, password, old["salt"])
                if (
                    not secrets.compare_digest(test, old["verifier"])
                    or user != old["username"]
                ):
                    raise Failure(401, "login_failed")
            elif not code or not secrets.compare_digest(
                code.encode(), self.path.read_bytes()
            ):
                raise Failure(401, "login_failed")
            if not old or change is not None:
                value = password if not old else change
                if len(value) < 12 or not user.strip():
                    raise Failure(400, "short_password")
                salt = secrets.token_bytes(16)
                verifier = await asyncio.to_thread(_hash, value, salt)
                self.db.execute(
                    "INSERT OR REPLACE INTO admin VALUES(1,?,?,?)",
                    (user, salt, verifier),
                )
                self.sessions.clear()
                self.path.unlink(missing_ok=True)
            self.failures.pop()
            self.sessions = {k: v for k, v in self.sessions.items() if v > now}
            if len(self.sessions) >= 16:
                self.sessions.pop(next(iter(self.sessions)))
            token = secrets.token_urlsafe(32)
            self.sessions[token] = now + 28800
            return {"token": token, "user": user}
