"""解析映射根以内的音乐目录。路径只在采集时短暂使用。"""

import re
import unicodedata
from collections import defaultdict

from . import quality, recognition
from .settings import parts
from .storage import digest

_DISC = re.compile(r"(?i)(?:(?:cd|disc|disk)\s*0*(\d{1,2})|第\s*0*(\d{1,2})\s*[碟盘])")
_RANGE = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*[-–—‐～~]\s*((?:19|20)\d{2})(?!\d)")
_GENERIC = re.compile(
    r"(?i)音乐|music|下载|downloads?|无损音乐|华语音乐|欧美音乐|日韩音乐|我的收藏|车载音乐|精选歌曲|新建文件夹|flac|mp3|dsd|hi-res|合集|群星|various artists"
)
_UNSAFE = re.compile(
    r"(?i)[/\\?&=:\x00-\x1f]|token|cookie|password|authorization|pickcode|apikey|secret|https?%|@|[0-9a-f]{24,}"
)


def key(field, text):
    """对比语义时统一标点、重音和规范字符，保留版本信息。"""
    return quality.normalize(field, recognition._key(field, text))[0]


def span(text):
    """返回精选集收录范围，禁止把范围端点当成发行年。"""
    m = _RANGE.search(text)
    return "-".join(m.groups()) if m and m[1] < m[2] else ""


def _name(text):
    s = unicodedata.normalize("NFKC", text).strip()
    if not s or len(s) > 160 or _GENERIC.fullmatch(s) or _UNSAFE.search(s):
        return ""
    return re.sub(
        r"(?i)\s*[\[(](?:flac|mp3|ape|dsd|hi-res|无损|[\d .-]+bit[- \d.]+khz)[\])]\s*$",
        "",
        s,
    ).strip()


def _album(name):
    if span(name):
        return name, ""
    m = re.fullmatch(r"((?:19|20)\d{2})\s*[-_. ]\s*(.+)", name)
    if m:
        return m[2], m[1]
    m = re.fullmatch(r"(.+?)\s*[\[(]((?:19|20)\d{2})[\])]", name)
    return (m[1], m[2]) if m else (name, "")


def parse(relative, local, scope, root):
    """仅保存文件名语义、候选层级和匿名目录标识。"""
    if not relative or not all(
        isinstance(p, str) and p not in ("", ".", "..") and "/" not in p
        for p in relative
    ):
        return {"error": "路径格式无效"}
    folders = list(relative[:-1])
    stem, sep, ext = relative[-1].rpartition(".")
    if not sep or not re.fullmatch(r"[A-Za-z0-9]{1,8}", ext):
        return {"error": "文件扩展名缺失或无效"}
    # 仅处理结尾的中文问号，保留查询参数及敏感片段拦截。
    title = _name(stem.removesuffix("？"))
    if not title:
        return {"error": "文件名为空、过长或含受限片段"}
    result = {
        "root": digest(scope, root),
        "folder": digest(scope, root, folders),
        "depth": len(folders),
    }
    if folders and (m := _DISC.fullmatch(folders[-1])):
        disc = int(m[1] or m[2])
        if not disc:
            return {"error": "碟号无效"}
        folders.pop()
        result["discNumber"] = str(disc)
    result["group"] = digest(scope, root, folders)
    result["level"] = len(folders)
    near = _name(folders[-1]) if folders else ""
    parent = _name(folders[-2]) if len(folders) > 1 else ""
    artist = local.get("artist", "")
    album = local.get("album", "")

    def matches(value):
        return bool(value and artist and key("artist", value) == key("artist", artist))

    if matches(near):
        result["artist"] = near
    elif near:
        left, sep, right = near.partition(" - ")
        if sep and matches(left):
            parent, near = left, right
        name, year = _album(near)
        if parent and (
            matches(parent)
            or album
            and (
                key("album", name) == key("album", album)
                or span(name)
                and span(name) == span(album)
            )
        ):
            result["artist"] = parent
        if (album and key("album", name) == key("album", album)) or result.get(
            "artist"
        ):
            result["album"] = name
            if year:
                result["year"] = year
            if years := span(name):
                result["range"] = years
    m = re.match(r"^0*(\d{1,3})\s*(?:[-.、_]\s*|\s+)(.+)$", title)
    if (
        m
        and int(m[1])
        and key("title", m[2])
        and not local.get("title", "").strip().startswith(m[1] + " ")
    ):
        result["track"] = str(int(m[1]))
        title = m[2]
    a, sep, b = title.partition(" - ")
    if sep:
        if matches(a):
            title = b
        elif matches(title.rpartition(" - ")[2]):
            title = title.rpartition(" - ")[0]
    result["title"] = title.strip()
    return result


def mapped(cfg, path, local, scope):
    """用配置中最长的映射根限定解析范围，避免读取上级私人目录。"""
    src = parts(path)
    remote = cfg.remote(path)
    prefix = max((p for p in cfg._roots() if src[: len(p)] == p), key=len)
    return parse(remote[-(len(src) - len(prefix)) :], local, scope, prefix)


def learn(samples):
    """分映射根学习可信原始标签对应的层级，排除自动补全和重复文件。"""
    patterns = defaultdict(dict)
    for entry in samples:
        path = entry["result"].get("directory", {})
        if not path.get("anchor") or not path.get("root"):
            continue
        local = entry["sample"]["local"]
        patterns[path["root"], path["level"]][entry["sample"]["identity"]] = (
            bool(
                path.get("artist")
                and key("artist", path["artist"]) == key("artist", local["artist"])
            ),
            bool(
                path.get("album")
                and key("album", path["album"]) == key("album", local["album"])
            ),
        )
    learned = {}
    for k, values in patterns.items():
        n = len(values)
        if n >= 5:
            learned[k] = [
                label
                for i, label in enumerate(("歌手", "专辑"))
                if sum(v[i] for v in values.values()) >= 0.9 * n
            ]
    return learned
