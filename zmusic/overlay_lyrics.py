"""只转换已保存的本地歌词，保留已有同步版本和原始语言。"""

import re
from xml.etree import ElementTree as ET

from . import overlay_store as store
from .matching import STAMP

META = re.compile(
    r"^\[(?:ar|ti|al|by|offset|length|re|ve|language):.*\]$", re.IGNORECASE
)
OFFSET = re.compile(r"^\[offset:\s*([+-]?\d{1,8})\s*\]$", re.IGNORECASE)


def parse(text):
    """将 LRC 多时间标签展开为毫秒时间轴，未标时的非空行不虚构时间。"""
    if (
        not text
        or len(text) > 128000
        or re.search(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]", text)
    ):
        return None
    timed = []
    plain = []
    offset = 0
    for line in text.lstrip("\ufeff").splitlines():
        line = line.strip()
        if match := OFFSET.fullmatch(line):
            offset = int(match[1])
        if not line or META.fullmatch(line):
            continue
        value = STAMP.sub("", line).strip()
        if not value:
            continue
        stamps = list(STAMP.finditer(line))
        if not stamps:
            plain.append({"value": value})
        for m in stamps:
            ms = (int(m[1]) * 60 + int(m[2])) * 1000 + int((m[3] or "").ljust(3, "0"))
            timed.append({"start": ms, "value": value})
        if len(timed) + len(plain) > 4096 or len(stamps) > 64:
            return None
    if not timed and not plain:
        return None
    if timed and plain:
        # 混合未标时翻译保留为纯文本，避免丢行或制造错误时间戳。
        plain = [
            {"value": STAMP.sub("", s).strip()}
            for s in text.splitlines()
            if s.strip() and not META.fullmatch(s.strip()) and STAMP.sub("", s).strip()
        ]
        timed = []
    out = {
        "lang": "und",
        "synced": bool(timed),
        "line": sorted(timed, key=lambda v: v["start"]) or plain,
    }
    if timed and offset:
        out["offset"] = offset
    return out


def locate(db, scope, opts, sid, artist, title):
    """旧接口要求艺人和歌名均一致，存在同名录音则不接管。"""
    if not opts["lyrics"]:
        return None
    if not sid:
        if not artist or not title:
            return None
        # 被动采集会让 song_index 失效，直接从当前证据中按标题缩小候选集。
        candidates = db.execute(
            """SELECT t.sid FROM tracks t WHERE t.scope=:scope AND (
            json_extract(t.summary,'$.title')=:title
            OR t.id IN (SELECT track FROM field_locks WHERE field='title' AND value=:title)
            OR t.id IN (SELECT c.track FROM online_current c JOIN online_events e ON e.id=c.event
                WHERE c.field='title' AND e.value=:title)
            OR t.sid IN (SELECT sid FROM corrections WHERE scope=:scope AND field='title'
                AND candidate=:title)) LIMIT 33""",
            {"scope": scope, "title": title},
        ).fetchall()
        if not candidates or len(candidates) > 32:
            return None
        tracks = store.tracks(db, scope, [r[0] for r in candidates])
        if len(tracks) != len(candidates):
            return None
        matches = []
        for t in tracks.values():
            final = {**t.summary, **store.effective(t, opts, t.summary)}
            if any(
                (artist, title) == (s.get("artist"), s.get("title"))
                for s in (t.summary, final)
            ):
                matches.append(t)
        return matches[0] if len(matches) == 1 else None
    return store.tracks(db, scope, [sid]).get(sid)


def find(db, scope, opts, sid, artist, title):
    """鉴权后按最新开关和歌曲身份读取歌词正文。"""
    t = locate(db, scope, opts, sid, artist, title)
    if not t:
        return None
    value = store.resource(db, t, "lyrics")
    entry = parse(value)
    if not entry:
        return None
    return t, entry, opts


def existing(doc, legacy):
    """识别上游已存在的普通歌词和真实同步时间轴。"""
    if legacy:
        text = (
            doc.root.findtext(doc.ns + "lyrics")
            if doc.xml
            else (doc.root.get("lyrics") or {}).get("value")
        )
        return 2 if text and STAMP.search(text) else int(bool(text and text.strip()))
    if doc.xml:
        entries = [
            {
                **e.attrib,
                "line": [
                    {**v.attrib, "value": v.text} for v in e.findall(doc.ns + "line")
                ],
            }
            for e in doc.root.iter(doc.ns + "structuredLyrics")
        ]
    else:
        entries = (doc.root.get("lyricsList") or {}).get("structuredLyrics") or []
    rank = 0
    for e in entries:
        lines = [v for v in e.get("line", []) if (v.get("value") or "").strip()]
        if lines:
            rank = 1
            if str(e.get("synced")).lower() == "true" and any(
                v.get("start") is not None for v in lines
            ):
                return 2
    return rank


def apply(doc, legacy, t, entry, opts, song):
    """人工确认优先，自动采纳只补空白或将普通歌词升级为同步歌词。"""
    if t.priority.get("lyrics", 1) < 3 and existing(doc, legacy) >= 1 + entry["synced"]:
        return None
    display = {**song, **store.effective(t, opts, song)}
    artist = display.get("artist", "")
    title = display.get("title", "")
    name = "lyrics" if legacy else "lyricsList"
    if legacy:
        payload = {
            "artist": artist,
            "title": title,
            "value": "\n".join(v["value"] for v in entry["line"]),
        }
    else:
        entry.update(displayArtist=artist, displayTitle=title)
        payload = {"structuredLyrics": [entry]}
    if not doc.xml:
        doc.root[name] = payload
    else:
        ns = doc.ns
        for old in doc.root.findall(ns + name):
            doc.root.remove(old)
        target = ET.SubElement(doc.root, ns + name)
        if legacy:
            target.attrib.update(artist=artist, title=title)
            target.text = payload["value"]
        else:
            attrs = {k: str(v) for k, v in entry.items() if k not in ("line", "synced")}
            attrs["synced"] = str(entry["synced"]).lower()
            structured = ET.SubElement(target, ns + "structuredLyrics", attrs)
            for line in entry["line"]:
                item = ET.SubElement(structured, ns + "line")
                if "start" in line:
                    item.set("start", str(line["start"]))
                item.text = line["value"]
    return doc.render()
