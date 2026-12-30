"""启动时一次性验证配置，映射只操作字符串。"""

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .cdn import valid_rule


class Failure(Exception):
    """携带可公开的分类，禁止附带上游正文。"""

    def __init__(self, status, code):
        self.status, self.code = status, code


def parts(path):
    """严格切分 POSIX 目录段，不自动消解越界路径。"""
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or re.search(r"[\\\x00-\x1f\x7f]", path)
    ):
        raise ValueError("invalid_path")
    result = tuple(path[1:].split("/"))
    if any(s in ("", ".", "..") for s in result):
        raise ValueError("invalid_segment")
    return result


class Model(BaseModel):
    """拒绝错误字段及隐式类型转换。"""

    model_config = ConfigDict(extra="forbid", strict=True)


def _origin(value):
    u = urlsplit(value)
    if (
        u.scheme not in ("http", "https")
        or not u.hostname
        or u.username is not None
        or u.path
        or u.query
        or u.fragment
        or "\\" in value
        or u.port == 0
        or re.search(r"[\s\x00-\x1f\x7f%?#@]", value)
    ):
        raise ValueError("invalid_origin")
    return value


class Server(Model):
    """监听及极音乐连接设置。"""

    proxy_port: int = Field(ge=1, le=65535)
    admin_port: int = Field(default=18026, ge=1, le=65535)
    upstream: str
    timeout_seconds: int = Field(default=20, ge=1, le=90)
    _validate = field_validator("upstream")(_origin)


class Source(Model):
    """可信授权源，响应字段由部署者核实。"""

    base_url: str
    token_file: str = Field(min_length=1)
    cookie_field: str = Field(pattern=r"^[\w-]+(\.[\w-]+)*$")
    _validate = field_validator("base_url")(_origin)


class Mapping(Model):
    """一组源目录及其对应的远端根。"""

    name: str
    enabled: bool = True
    local_enabled: bool
    nas_local_dir: str | None = None
    mount_115_dir: str | None = None
    remote_115_dir: str

    def sources(self):
        """列出启用的上游路径和来源类型，播放与原文件整理共用。"""
        if self.enabled:
            if self.local_enabled:
                yield self.nas_local_dir, "NAS 本地"
            if self.mount_115_dir:
                yield self.mount_115_dir, "115 挂载"


class Playback(Model):
    """安全策略不能通过配置关闭。"""

    verify_size: bool = True
    forward_user_agent: bool = True
    allow_nas_proxy: bool = False
    allow_transcode: bool = False
    cdn_hosts: list[str] = Field(default_factory=list)
    concurrency: int = Field(default=4, ge=1, le=8)
    queue_size: int = Field(default=8, ge=0, le=64)
    queue_timeout_ms: int = Field(default=3000, ge=100, le=10000)


class Cache(Model):
    """零表示不使用缓存。"""

    file_id_ttl_seconds: int = Field(default=86400, ge=0, le=604800)
    directory_ttl_seconds: int = Field(default=43200, ge=0, le=604800)
    cache_signed_urls: bool = False


def sync_enabled(cfg):
    """旧配置继承环境变量，保存后完全以系统设置为准。"""
    return getattr(cfg, "sync_115", os.getenv("ZMUSIC_115_SYNC") == "1") is True


class Settings(Model):
    """从 YAML 加载的完整运行合同。"""

    server: Server
    tgtodrive: Source
    mappings: list[Mapping] = Field(min_length=1)
    playback: Playback
    cache: Cache = Field(default_factory=Cache)
    log_days: int = Field(default=7, ge=1, le=90)
    log_titles: bool = False
    sync_115: bool = Field(
        default_factory=lambda: os.getenv("ZMUSIC_115_SYNC") == "1", strict=True
    )
    check_enabled: bool = False
    check_minutes: int = Field(default=30, ge=5, le=1440)

    def _roots(self):
        roots = {}
        for m in self.mappings:
            dest = parts(m.remote_115_dir)
            if not m.enabled:
                continue
            if not m.local_enabled and not m.mount_115_dir:
                raise ValueError("missing_source")
            for source, _ in m.sources():
                key = parts(source)
                if roots.setdefault(key, dest) != dest:
                    raise ValueError("mapping_conflict")
        return roots

    @model_validator(mode="after")
    def _validate(self):
        p = self.playback
        if self.server.admin_port == self.server.proxy_port:
            raise ValueError("port_conflict")
        if (
            p.allow_nas_proxy
            or p.allow_transcode
            or not p.verify_size
            or not p.forward_user_agent
            or self.cache.cache_signed_urls
        ):
            raise ValueError("unsafe_playback_policy")
        for host in p.cdn_hosts:
            if not valid_rule(host):
                raise ValueError("invalid_cdn_hostname")
        self._roots()
        return self

    def remote(self, path):
        """按最长完整前缀映射已鉴权的文件路径。"""
        try:
            src = parts(path)
        except ValueError:
            raise Failure(403, "invalid_path") from None
        roots = self._roots()
        for key in sorted(roots, key=len, reverse=True):
            if src[: len(key)] == key:
                if len(src) == len(key):
                    break
                return roots[key] + src[len(key) :]
        raise Failure(403, "unmapped")


def load(path):
    """读取唯一配置文件，不写入默认值。"""
    raw = yaml.safe_load(Path(path).read_text("utf-8-sig"))
    if (
        isinstance(raw, dict)
        and isinstance(raw.get("server"), dict)
        and raw["server"].get("proxy_port") == 18026
    ):
        raw["server"].setdefault("admin_port", 18027)
    return Settings.model_validate(raw)
