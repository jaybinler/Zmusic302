"""歌名及署名比较键。只用于检索与比对，不覆盖标签。"""

import re
import unicodedata
from . import quality

_FEAT = re.compile(
    r"(?i)\s*[\[(]\s*(?:feat(?:uring)?|ft)\.?\s+([^\[\]()]{1,100})[\])]\s*$"
)
_SPLIT = re.compile(r"(?i)[,、;/&]|\s+(?:feat(?:uring)?\.?|ft\.?|×)\s+")
_ALIAS = re.compile(r"([^()]{1,80})\s*\(([^()]{1,80})\)")
_PUNCT = str.maketrans("[]‧–—‐‑", "()·----")


def clean(value):
    """统一全角字符、括号、连字符和组合重音。"""
    text = unicodedata.normalize("NFKC", value).translate(_PUNCT)
    return unicodedata.normalize(
        "NFC",
        re.sub(
            r"(?<=[a-zA-Z])[\u0300\u0301\u0302\u0303\u0308\u030a\u0327]+",
            "",
            unicodedata.normalize("NFD", text),
        ),
    )


def _parts(value):
    return [v.strip() for v in _SPLIT.split(clean(value)) if v.strip()]


def _alias(value):
    m = _ALIAS.fullmatch(value)
    if (
        m
        and any(re.fullmatch(r"[\u3400-\u9fff· ]{2,}", s) for s in m.groups())
        and any(re.fullmatch(r"[A-Za-z][A-Za-z .'’-]{1,}", s) for s in m.groups())
    ):
        return m.groups()
    return (value,)


def _pair(row):
    title = clean(row.get("title", ""))
    parts = _parts(row.get("artist", ""))
    if parts and (m := _FEAT.search(title)) and title[: m.start()].strip():
        guests = _parts(m[1])
        if guests:
            title = title[: m.start()].strip()
            parts.extend(guests)
    return title, parts


def compare(left, right, version):
    """保留完整合唱阵容。别名只接受明确并列的中英文署名，须另有专辑和时长证据。"""
    a, artists = _pair(left)
    b, others = _pair(right)

    def key(s):
        return quality.normalize("artist", s)[0]

    names = {key(s) for s in artists}
    peers = {key(s) for s in others}
    if not names or not peers or "" in names | peers:
        return None
    kind = "合唱署名" if len(names) > 1 else "字符标准化"
    if names != peers:
        if (
            len(artists) != 1
            or len(others) != 1
            or version.search(quality.simplified(artists[0] + " " + others[0]))
        ):
            return None
        if not {key(v) for v in _alias(artists[0])} & {
            key(v) for v in _alias(others[0])
        }:
            return None
        kind = "双语署名"
    if (
        not quality.normalize("title", a)[0]
        or quality.normalize("title", a)[0] != quality.normalize("title", b)[0]
    ):
        return None
    return kind


def alternative(title, artist):
    """最多追加一条有明确变化的默认检索词，保留曲名版本说明。"""
    name, parts = _pair({"title": title, "artist": artist})
    if not parts or not name:
        return ""
    first = _alias(parts[0])[0].strip()
    query = quality.simplified(name + " " + first)
    if (
        query == title + " " + artist
        or len(query) > 256
        or re.search(
            r"(?i)[\\:/?=&\x00-\x1f]|password|cookie|token|authorization", query
        )
    ):
        return ""
    return query
