"""单曲版本判断和时间轴核验，不进行网络或数据库操作。"""

import re

from . import evidence, quality, rules, song_keys
from .companions import lyric_type

DURATION_TOLERANCE = 2
FIELDS = (
    "artist",
    "album",
    "year",
    "albumArtist",
    "discNumber",
    "track",
    "coverArt",
    "lyrics",
)
LABELS = {
    "title": "曲名",
    "artist": "歌手",
    "album": "专辑",
    "duration": "时长",
    "discNumber": "碟号",
    "track": "轨号",
    "year": "年份",
}
VERSION = re.compile(
    r"现场|演唱会|翻唱|重制|重录|混音|伴奏|纯音乐|钢琴版|DJ版|加速版|降调版|原声|合辑|精选|典藏|金曲|群星|纪念|豪华|清唱|不插电|[国粤]语版|(?<![a-z])(?:live|cover|remaster(?:ed)?|remix|instrumental|deluxe|acoustic|karaoke|version|edit|demo|unplugged|mono|stereo|compilation)(?![a-z])",
    re.IGNORECASE,
)
STAMP = re.compile(r"\[(\d{1,3}):([0-5]\d)(?:[.:](\d{1,3}))?\]")


def _seconds(item):
    return float(rules.number("duration", item.get("duration", "")) or 0)


def lyric_status(text):
    """识别平台占位内容，避免把提示语或整首重复内容当作歌词。"""
    lines = [
        re.sub(r"\[[^\]]*\]|\s+|[。！!，,.~～]", "", s).casefold()
        for s in text.splitlines()
    ]
    lines = [s for s in lines if s]
    if not lines:
        return "歌词正文为空"
    if all(
        re.fullmatch(
            r"(?:本歌曲?为?)?纯音乐(?:请欣赏|无歌词|请您欣赏)?|instrumental", s
        )
        for s in lines
    ):
        return "纯音乐"
    if all(
        re.fullmatch(
            r"(?:暂时)?暂无歌词|暂无歌词信息|暂无同步歌词|该歌曲暂无歌词|nolyrics(?:available)?",
            s,
        )
        for s in lines
    ):
        return "暂无歌词"
    if len(lines) >= 5 and len(set(lines)) == 1:
        return "歌词整段重复"
    return ""


def _timeline(local, row):
    text = row["lyrics"]
    stamps = [
        int(m) * 60 + int(s) + float("0." + (f or "0"))
        for m, s, f in STAMP.findall(text)
    ]
    if problem := lyric_status(text):
        return "异常", problem
    if any(
        re.search(r"\[(?:ti|ar):", line, re.I) and STAMP.search(line)
        for line in text.splitlines()
    ):
        return "异常", "时间轴异常"
    if not stamps and not row.get("synced") and not re.search(r"\[\d+:", text):
        return "纯文本", "已有同步歌词" if lyric_type(
            local.get("lyrics", "")
        ) == "同步歌词" or local.get("synced") else ""
    if (
        not stamps
        or len(stamps) != len(re.findall(r"\[\d+:", text))
        or not STAMP.sub("", text).strip()
        or stamps != sorted(stamps)
        or any(
            not re.fullmatch(r"[+-]?0+", m.strip())
            for m in re.findall(r"\[offset:([^\]]*)\]", text, re.I)
        )
        or any(
            STAMP.search(line) and not STAMP.match(line.strip().lstrip("\ufeff"))
            for line in text.splitlines()
        )
    ):
        return "异常", "时间轴异常"
    length = _seconds(local) or _seconds(row)
    if (
        not length
        or stamps[-1] > length + 2
        or _seconds(local)
        and _seconds(row)
        and abs(length - _seconds(row)) > 3
    ):
        return "异常", "歌词时长不符或未知"
    return f"同步歌词 · {len(stamps)} 个时间点 · 末尾 {stamps[-1]:g} 秒", ""


def duplicate_lyrics(local, text):
    if isinstance(text, evidence.ResourceDigest):
        return text.metadata["duplicate"]
    return quality.lyric_signature(text) in [
        quality.lyric_signature(local.get("lyrics", "")),
        *local.get("lyricHashes", []),
    ]


def assess(local, row):
    """评分只用于排序。关键证据不足、版本不明或资源异常时禁止自动采纳。"""
    points, conflicts, blocked = {}, [], {}
    for k, w in (
        ("title", 30),
        ("artist", 25),
        ("album", 15),
        ("duration", 20),
        ("discNumber", 0),
        ("track", 0),
        ("year", 0),
    ):
        a, b = (quality.normalize(k, x.get(k, ""))[0] for x in (local, row))
        if k == "duration":
            a, b = _seconds(local), _seconds(row)
        ok = bool(
            a
            and b
            and (abs(a - b) <= DURATION_TOLERANCE if k == "duration" else a == b)
        )
        if k == "discNumber" and b and local.get("discHint") and local["discHint"] != b:
            if "碟号不一致" not in conflicts:
                conflicts.append("碟号不一致")
        if w:
            points[LABELS[k]] = w if ok else 0
        if a and b and not ok and LABELS[k] + "不一致" not in conflicts:
            conflicts.append(LABELS[k] + "不一致")
        elif w and not ok:
            conflicts.append(LABELS[k] + "证据不足")
    if (
        (not points["曲名"] or not points["歌手"])
        and points["时长"]
        and points["专辑"]
        and not row.get("edition")
    ):
        method = song_keys.compare(local, row, VERSION)
        if method:
            points.update(曲名=30, 歌手=25)
            conflicts = [c for c in conflicts if c not in ("曲名不一致", "歌手不一致")]
            row = dict(row, creditMatch=method)
    versions = [
        set(
            VERSION.findall(
                quality.simplified(
                    " ".join(
                        x.get(k, "") for k in ("title", "album", "edition")
                    ).lower()
                )
            )
        )
        for x in (local, row)
    ]
    points["版本"] = 10 if versions[0] == versions[1] else 0
    if any(versions):
        conflicts.append("核对版本 · " + " / ".join(sorted(set.union(*versions))))
    if row.get("lyrics"):
        text = row["lyrics"]
        if isinstance(text, evidence.ResourceDigest):
            row["lyricType"], problem = text.metadata["timeline"]
        else:
            row["lyricType"], problem = _timeline(local, row)
        if (
            problem
            or versions[0] != versions[1]
            or any(
                x in conflicts
                for x in ("曲名不一致", "歌手不一致", "时长不一致", "碟号不一致")
            )
        ):
            blocked["lyrics"] = problem or "录音版本冲突"
        elif duplicate_lyrics(local, text):
            blocked["lyrics"] = "歌词内容重复"
    if row.get("instrumental") in (True, "True", "1"):
        blocked["lyrics"] = "纯音乐"
    for field in ("year", "discNumber", "track"):
        if field in row and rules.validity(field, row[field]) != "有效":
            blocked[field] = "无效数值"
    if row.get("date") and not rules.number("year", row["date"]):
        blocked["year"] = "发行日期无效"
    score = sum(points.values())
    return dict(
        row,
        score=score,
        points=points,
        conflicts=conflicts,
        blocked=blocked,
        eligible=score >= 95
        and not conflicts
        and not row.get("edition")
        and not row.get("coverError")
        and not row.get("lyricError")
        and not local.get("multi"),
    )


def automatic(local, rows):
    """只在唯一高分且有充分分差时返回可安全填空的字段。"""
    if (
        not rows
        or not rows[0]["eligible"]
        or len(rows) > 1
        and rows[0]["score"] - rows[1]["score"] < 10
    ):
        return []
    best = rows[0]
    return [
        k
        for k in FIELDS
        if best.get(k)
        and not local.get(k)
        and k not in best["blocked"]
        and k in local["missing"]
        and k not in local["manual"]
        and (k != "lyrics" or best.get("synced"))
        and (k != "coverArt" or bool(best.get("release")))
        and (
            k not in ("year", "track", "discNumber", "albumArtist")
            or best.get("release")
            and not local.get("multi")
        )
    ]


def consensus(local, rows):
    """仅采纳不同来源均符合高置信度并逐字一致的字段，保留同源多版本歧义。"""
    if len(rows) < 2:
        return []
    top = [r for r in rows if rows[0]["score"] - r["score"] < 10]
    if len(top) < 2 or len({r["source"] for r in top}) != len(top):
        return []
    for k in (
        "title",
        "artist",
        "album",
        "duration",
        "discNumber",
        "track",
        "year",
        "date",
    ):
        if len({r.get(k) for r in top}) != 1:
            return []
    common = set.intersection(*(set(automatic(local, [r])) for r in top))
    return [k for k in FIELDS if k in common and len({r[k] for r in top}) == 1]
