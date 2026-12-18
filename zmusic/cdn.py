"""CDN 授权只匹配完整主机或指定域名下的子域名。"""

import re
from functools import lru_cache

from publicsuffixlist import PublicSuffixList

_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


@lru_cache(maxsize=1)
def _suffixes():
    return PublicSuffixList()


def valid_host(host: str) -> bool:
    """校验规范化的 ASCII 主机名，拒绝 IP、端口和空标签。"""
    return len(host) <= 253 and _HOST.fullmatch(host) is not None


@lru_cache(maxsize=512)
def valid_rule(rule: str) -> bool:
    """通配符只允许出现在首个标签，禁止授权整个公共或托管后缀。"""
    if not rule.startswith("*."):
        return valid_host(rule)
    base = rule[2:]
    return (
        len(base) <= 251 and valid_host(base) and bool(_suffixes().privatesuffix(base))
    )


def approved(host: str, rules: list[str]) -> bool:
    """按 DNS 标签边界匹配，不让通配符覆盖裸域或名称相似的其他站点。"""
    if not valid_host(host):
        return False
    return any(
        rule == host
        or rule.startswith("*.")
        and valid_rule(rule)
        and host.endswith(rule[1:])
        for rule in rules
    )
