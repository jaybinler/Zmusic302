"""离线验证通配符边界、轮换节点与每次访问的地址校验。"""

import asyncio
import socket

import pytest

from zmusic import cloud
from zmusic.cdn import approved, valid_rule
from zmusic.settings import Failure, load


@pytest.mark.parametrize(
    "rule",
    [
        "*",
        "*.net",
        "*.com.cn",
        "*.co.uk",
        "*.github.io",
        "*.127.0.0.1",
        "https://*.example.org",
        "cdn*.example.org",
        "*.*.example.org",
        "*.example.org:443",
        "*.example.org/",
        "*.example.org.",
        "*.bad-.org",
    ],
)
def test_reject_broad_or_malformed_rule(rule):
    assert not valid_rule(rule)


def test_only_descendants():
    rules = ["*.115cdn.net", "*.media.example.org", "single.example.org"]
    for host in (
        "a.115cdn.net",
        "a.b.115cdn.net",
        "x.media.example.org",
        "single.example.org",
    ):
        assert approved(host, rules)
    for host in (
        "115cdn.net",
        "fake115cdn.net",
        "a.115cdn.net.invalid",
        "media.example.org",
        "b.single.example.org",
        ".115cdn.net",
        "ab..115cdn.net",
    ):
        assert not approved(host, rules)


def test_rotation_and_revoke(monkeypatch):
    cfg = load("config.example.yaml")
    rules = cfg.playback.cdn_hosts
    rules.append("*.115cdn.net")
    seen = []

    def lookup(host, *args, **kwargs):
        seen.append(host)
        return [(2, 1, 6, "", ("8.8.8.8", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    record = {}
    for node in ("a", "b.edge"):
        url = f"https://{node}.115cdn.net/asset"
        cloud.discover(url, cfg, None, "原曲", record)
        asyncio.run(cloud.validate(url, rules))
    assert seen == ["a.115cdn.net", "b.edge.115cdn.net"] and not record
    rules.clear()
    cloud.discover(url, cfg, None, "原曲", record)
    assert record["hosts"]["原曲"] == "b.edge.115cdn.net"
    with pytest.raises(Failure) as err:
        asyncio.run(cloud.validate(url, rules))
    assert err.value.code == "unapproved_host" and len(seen) == 2


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.1", "::1", "fe80::1"])
def test_all_addresses_must_be_public(monkeypatch, address):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            (2, 1, 6, "", ("8.8.8.8", 443)),
            (2, 1, 6, "", (address, 443)),
        ],
    )
    with pytest.raises(Failure) as err:
        asyncio.run(cloud.validate("https://new.115cdn.net/audio", ["*.115cdn.net"]))
    assert err.value.code == "non_public_target"
