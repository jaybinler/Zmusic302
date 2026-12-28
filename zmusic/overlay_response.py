"""在上游成功响应的副本中仅改写歌曲、专辑展示字段。"""

import json
from collections import defaultdict
from xml.etree import ElementTree as ET

from fastapi.responses import Response

from . import overlay_store as store

SONGS = {
    "getSong",
    "getAlbum",
    "getMusicDirectory",
    "search",
    "search2",
    "search3",
    "getRandomSongs",
    "getSongsByGenre",
    "getPlaylist",
    "getPlayQueue",
    "getStarred",
    "getStarred2",
    "getSimilarSongs",
    "getSimilarSongs2",
    "getTopSongs",
    "getAlbumList",
    "getAlbumList2",
    "getArtist",
    "getBookmarks",
}
NODES = {"entry", "song", "child", "match"}


class Document:
    """统一处理 Subsonic 响应封装，未修改时直接返回原始字节。"""

    def __init__(self, response):
        self.original = response
        self.xml = response.media_type.endswith("xml")
        if self.xml:
            self.root = ET.fromstring(response.body)
            self.meta = self.root.attrib
            self.ns = (
                self.root.tag.rpartition("}")[0] + "}" if "}" in self.root.tag else ""
            )
        else:
            self.data = json.loads(response.body)
            self.root = self.meta = self.data["subsonic-response"]
        self.ok = self.meta.get("status") == "ok" and (
            self.root.find(self.ns + "error") is None
            if self.xml
            else "error" not in self.root
        )

    def absent(self):
        """仅识别版本不支持、资源缺失，保留鉴权等其他业务错误。"""
        error = (
            self.root.find(self.ns + "error") if self.xml else self.root.get("error")
        )
        return (
            self.meta.get("status") == "failed"
            and error is not None
            and str(error.get("code")) in ("20", "30", "70")
        )

    def nodes(self):
        """枚举歌曲、专辑及其嵌套列表，不重排分页结果。"""
        if self.xml:
            for e in self.root.iter():
                name = e.tag.removeprefix(self.ns)
                if name in NODES | {"album"}:
                    yield name, e.attrib
        else:
            stack = [("", self.root)]
            while stack:
                name, item = stack.pop()
                if isinstance(item, list):
                    stack.extend((name, v) for v in item)
                elif isinstance(item, dict):
                    if name in NODES | {"album"}:
                        yield name, item
                    stack.extend(item.items())

    def render(self):
        """按原格式输出，保留 XML 默认命名空间。"""
        if self.xml:
            if self.ns:
                for e in self.root.iter():
                    e.tag = e.tag.removeprefix(self.ns)
                self.root.set("xmlns", self.ns[1:-1])
            raw = ET.tostring(self.root, encoding="utf-8", xml_declaration=True)
        else:
            raw = json.dumps(
                self.data, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode()
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("metadata_limit")
        return Response(raw, media_type=self.original.media_type)


def cover(scope, opts, t, old):
    """优先人工指定的封面，自动值只补缺失或已核实失效的引用。"""
    if (
        opts["coverArt"]
        and t.values.get("coverArt")
        and (not old or t.priority["coverArt"] >= 3 or t.invalid_art == old)
    ):
        return t.art_id(scope)
    return old


def song_fields(scope, opts, t, song):
    """返回与诊断共用的最终字段，不修改歌曲身份。"""
    out = store.effective(t, opts, song)
    art = cover(scope, opts, t, song.get("coverArt"))
    if art:
        out["coverArt"] = art
    return out


def _album(scope, opts, members, node):
    out = {}
    for key, name in (("album", "name"), ("albumArtist", "artist"), ("year", "year")):
        values = set()
        for t in members:
            item = store.effective(t, opts, {key: node.get(name)})
            if key in item:
                values.add(item[key])
        if (
            len(values) == 1
            and len(
                {
                    str(t.values.get(key) or t.summary.get(key))
                    for t in members
                    if t.values.get(key) or t.summary.get(key)
                }
            )
            <= 1
        ):
            out[name] = values.pop()
            if name == "name" and "title" in node:
                out["title"] = out[name]
    arts = [t for t in members if t.values.get("coverArt")]
    if len({t.values["coverArt"] for t in arts}) == 1:
        best = max(arts, key=lambda t: (t.priority["coverArt"], -t.tid))
        art = cover(scope, opts, best, node.get("coverArt"))
        if art:
            out["coverArt"] = art
    return out


def merge(db, scope, opts, doc):
    """同一响应仅做一次集合读取，专辑按稳定 ID 归组。"""
    nodes = [
        (kind, v)
        for kind, v in doc.nodes()
        if v.get("id")
        and not any(
            str(v.get(k)).lower() in ("true", "1")
            for k in (("isVideo",) if kind == "album" else ("isDir", "isVideo"))
        )
    ]
    songs = {str(v["id"]) for k, v in nodes if k != "album"}
    albums = {str(v["id"]) for k, v in nodes if k == "album" and str(v["id"]) != "0"}
    if not nodes:
        return doc.original, 0
    tracks = store.tracks(db, scope, songs, albums)
    for kind, node in nodes:
        if kind != "album":
            sid = str(node["id"])
            if sid in tracks and not tracks[sid].matches(node):
                del tracks[sid]
    groups = defaultdict(list)
    for t in tracks.values():
        aid = t.summary.get("albumId")
        if aid in albums:
            groups[aid].append(t)
    changed = False
    count = 0
    for kind, node in nodes:
        sid = str(node["id"])
        if kind == "album":
            updates = _album(scope, opts, groups[sid], node)
        else:
            track = tracks.get(sid)
            if not track or not track.matches(node):
                continue
            updates = song_fields(scope, opts, track, node)
        if doc.xml:
            updates = {k: str(v) for k, v in updates.items()}
        if any(node.get(k) != v for k, v in updates.items()):
            node.update(updates)
            changed = True
            count += kind != "album"
    return doc.render() if changed else doc.original, count
