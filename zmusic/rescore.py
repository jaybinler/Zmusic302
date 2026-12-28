"""对本地候选逐字段重新评估。纯函数，不访问网络或资料库。"""

import re
from collections import defaultdict

from . import album_match, domestic, matching, quality, rules
from . import evidence as support

RESOURCE = {"coverArt", "lyrics"}
LABELS = {
    **matching.LABELS,
    "lyrics": "歌词",
    "coverArt": "封面",
    "albumArtist": "专辑艺术家",
}
_DERIVED = {
    "creditMatch",
    "eligible",
    "score",
    "points",
    "conflicts",
    "blocked",
    "lyricType",
    "corroborated",
    "synced",
}


def title(text):
    """只在查询和比较时移除明确的序号和音频文件扩展名。"""
    text = re.sub(
        r"(?i)\.(mp3|flac|m4a|wav|ogg|opus|aac|ape|wma|alac|dsf|dff)$", "", text.strip()
    )
    return quality.title_query(
        re.sub(r"(?i)^(?:cd\s*\d+\s*[-_. ]+)?track\s*\d{1,3}\s*[-_. ]+", "", text)
    )


def rank(local, rows, *, legacy=False):
    """移除历史评分，以本地实际可用证据为分母。相同平台、录音和发行下的重复条目只计一次。"""
    base = dict(
        local,
        title=album_match.title(title(local.get("title", "")), local.get("artist", "")),
    )
    denominator = 100 - sum(
        w
        for k, w in (("album", 15), ("artist", 25), ("duration", 20))
        if not local.get(k)
    )
    unique = {}
    for raw in rows:
        row = {k: v for k, v in raw.items() if k not in _DERIVED}
        if not row.get("id") or not row.get("title") or not row.get("source"):
            continue
        if row.get("discNumber") and row["source"] in domestic.SOURCES:
            row["discNumber"] = domestic.disc_position(row["discNumber"])
        if row.get("lyrics"):
            text = row["lyrics"]
            row["synced"] = (
                text.metadata["synced"]
                if isinstance(text, support.ResourceDigest)
                else bool(matching.STAMP.search(text))
            )
        scored = album_match.comparable(
            base,
            dict(
                row, title=album_match.title(title(row["title"]), row.get("artist", ""))
            ),
        )
        scored["title"] = row["title"]
        scored["score"] = min(
            100, round(100 * sum(scored["points"].values()) / denominator)
        )
        if not local.get("duration") or not (local.get("artist") or local.get("album")):
            scored["score"] = min(scored["score"], 89)
        ident = tuple(
            row.get(k)
            for k in (
                "source",
                "id",
                "release",
                "title",
                "artist",
                "album",
                "duration",
                "edition",
                "year",
                "track",
                "discNumber",
                "albumArtist",
                "lyrics",
                "coverArt",
            )
        )
        if not legacy and scored.get("albumScore", 0) > unique.get(ident, {}).get(
            "albumScore", 0
        ):
            unique[ident] = scored
        unique.setdefault(ident, scored)
    return sorted(
        unique.values(),
        key=lambda r: (
            r["score"],
            0 if legacy else r.get("albumScore", 0),
            False if legacy else bool(r.get("orderAligned")),
            bool(r.get("release")),
            bool(r.get("loaded")),
        ),
        reverse=True,
    )


def _recording(local, row):
    p = row["points"]
    return (
        row["score"] >= 95
        and p["曲名"]
        and p["时长"]
        and (p["歌手"] if local.get("artist") else p["专辑"] and row.get("artist"))
        and not local.get("multi")
        and not row.get("edition")
        and not any(
            c.startswith("核对版本") or c in ("碟号不一致", "轨号不一致", "专辑不一致")
            for c in row["conflicts"]
        )
    )


def _norm(k, v):
    if k in RESOURCE:
        return v
    return quality.normalize(k, v)[0]


def _value(k, rows):
    choices = defaultdict(list)
    for r in rows:
        if not r.get(k) or k in r["blocked"]:
            continue
        if k == "lyrics" and (not r.get("synced") or r.get("lyricError")):
            continue
        if k == "coverArt" and (not r.get("coverSource") or r.get("coverError")):
            continue
        if k not in ("lyrics", "artist", "album") and not r.get("release"):
            continue
        value = _norm(k, r[k])
        if value:
            choices[value].append(r)
    return choices


def decide(local, rows, targets, mode="strict"):
    """逐字段选择可追溯的候选。缺少歌手或发行锚点时要求独立平台交叉验证。"""
    smart = mode in ("smart", "relaxed")
    strong = [r for r in rows if (aligned(local, r) if smart else _recording(local, r))]
    needs_artist = not local.get("artist")
    needs_album = not local.get("album")
    artists = _value("artist", strong)
    albums = _value("album", strong)

    def confirmed(group):
        return (
            len(group) == 1
            and len({r["source"] for r in next(iter(group.values()))}) >= 2
        )

    selected = {}
    reasons = {}
    for k in targets:
        if local.get(k) or k in local["manual"] or k not in local["missing"]:
            reasons[k] = "已有值或受保护"
            continue
        if smart and k == "lyrics" and local.get("artist"):
            recordings = [r for r in rows if recording_match(r)]
            if recordings:
                synced = _value(k, recordings)
                if (
                    synced
                    and (len(synced) == 1 or support.equivalent(k, synced))
                    and (
                        any(
                            "专辑不一致" not in r["conflicts"]
                            for group in synced.values()
                            for r in group
                        )
                        or len(
                            {r["source"] for group in synced.values() for r in group}
                        )
                        >= 2
                    )
                ):
                    matches = [r for group in synced.values() for r in group]
                    matches.sort(
                        key=lambda r: (
                            r["points"]["专辑"],
                            -abs(matching._seconds(local) - matching._seconds(r)),
                            bool(r.get("loaded")),
                        ),
                        reverse=True,
                    )
                    selected[k] = dict(
                        matches[0], corroborated=sorted({r["source"] for r in matches})
                    )
                    continue
                if len(synced) > 1:
                    reasons[k] = "候选值不一致"
                    continue
        if k == "lyrics" and not any(
            r.get("lyrics") and "lyrics" not in r["blocked"] for r in strong
        ):
            states = {r["blocked"].get("lyrics") for r in strong}
            if "纯音乐" in states:
                reasons[k] = "纯音乐"
                continue
            if (
                "暂无歌词" in states
                or strong
                and not any(
                    r.get("lyrics") or r.get("lyricError") or r.get("loaded") is False
                    for r in strong
                )
            ):
                reasons[k] = "暂无歌词"
                continue
        if not strong:
            reasons[k] = "版本冲突或录音证据不足" if rows else "无候选"
            continue
        if smart and (
            (needs_artist and len(artists) > 1)
            or (needs_album and k not in ("lyrics", "artist") and len(albums) > 1)
        ):
            reasons[k] = "候选值不一致"
            continue
        if needs_artist and not confirmed(artists):
            reasons[k] = "歌手缺少跨平台佐证"
            continue
        if (
            k not in ("artist", "lyrics")
            and needs_album
            and not confirmed(albums)
            and not (
                smart
                and len(albums) == 1
                and any(
                    r.get("release") and r.get("album") and r["points"]["时长"]
                    for r in strong
                )
            )
        ):
            reasons[k] = "专辑缺少跨平台佐证"
            continue
        evidence = (
            strong
            if k in ("lyrics", "artist")
            else [
                r
                for r in strong
                if r.get("album")
                and "年份不一致" not in r["conflicts"]
                and (not smart or not local.get("album") or r["points"]["专辑"])
            ]
        )
        if k == "coverArt" and smart:
            evidence = [
                r
                for r in evidence
                if not (
                    local.get("albumArtist")
                    and r.get("albumArtist")
                    and _norm("albumArtist", local["albumArtist"])
                    != _norm("albumArtist", r["albumArtist"])
                )
            ]
            if (
                len(
                    {
                        _norm("year", r["year"])
                        for r in evidence
                        if r.get("year") and "year" not in r["blocked"]
                    }
                )
                > 1
            ):
                reasons[k] = "发行版本有分歧"
                continue
        values = _value(k, evidence)
        if not values:
            reasons[k] = (
                "资源正文未缓存"
                if k in RESOURCE
                and any(
                    r["source"] in domestic.SOURCES and r.get("loaded") is False
                    for r in evidence
                )
                else "候选值未通过校验"
                if any(r.get(k) for r in rows)
                else "无字段候选"
            )
            continue
        if len(values) > 1 and smart and support.equivalent(k, values):
            group = sorted(
                (r for v in values.values() for r in v),
                key=lambda r: r.get("coverArea", 0),
                reverse=True,
            )
        elif (
            len(values) > 1
            and smart
            and k in ("albumArtist", "discNumber", "track")
            and (consensus := support.consensus(values))
        ):
            group = consensus
        elif len(values) > 1:
            reasons[k] = "候选值不一致"
            continue
        else:
            group = next(iter(values.values()))
        if (
            not smart
            and k not in ("artist", "lyrics", "album")
            and any(
                len(_value(key, evidence)) > 1
                for key in ("year", "track", "discNumber", "albumArtist")
            )
        ):
            reasons[k] = "发行版本有分歧"
            continue
        if (
            not smart
            and k in ("discNumber", "track")
            and not local.get("discNumber")
            and not confirmed(values)
        ):
            reasons[k] = "碟轨缺少跨平台佐证"
            continue
        if (
            smart
            and not confirmed(values)
            and not (
                k == "albumArtist"
                and any(
                    r.get("sharedCredit")
                    and r["points"]["专辑"]
                    and r["points"]["歌手"]
                    for r in group
                )
            )
            and not any(
                r["points"]["时长"]
                or (
                    mode == "relaxed"
                    and r["points"]["专辑"]
                    and r.get("release")
                    and k not in RESOURCE
                )
                for r in group
            )
        ):
            reasons[k] = "时长不足且缺少跨平台佐证"
            continue
        if smart and any(r["points"]["时长"] for r in group):
            group = [r for r in group if r["points"]["时长"]] + [
                r for r in group if not r["points"]["时长"]
            ]
        chosen = group[0].copy()
        chosen["corroborated"] = sorted({r["source"] for r in group})
        selected[k] = chosen
    return selected, reasons


def detail_target(local, rows, remaining, enabled):
    """每首最多选一个已知标识补取缺少的资源，拒绝用关键词重新搜索。"""
    resources = remaining & RESOURCE
    if "lyrics" in resources and any(
        r.get("blocked", {}).get("lyrics") == "纯音乐" and aligned(local, r)
        for r in rows
    ):
        resources.discard("lyrics")
    if (
        not resources
        or local.get("multi")
        or not local.get("artist")
        or not local.get("duration")
    ):
        return None
    for row in rows:
        src = row["source"]
        if (
            src not in enabled
            or src not in domestic.SOURCES
            or row.get("loaded") is not False
        ):
            continue
        if not row["points"]["曲名"] or not row["points"]["歌手"] or row.get("edition"):
            continue
        if any(
            x.endswith("不一致") or x.startswith("核对版本") for x in row["conflicts"]
        ):
            continue
        if (
            not row.get("duration")
            and sum(
                r["source"] == src
                and r["points"]["曲名"] > 0
                and r["points"]["歌手"] > 0
                for r in rows
            )
            > 1
        ):
            continue
        return row
    return None


def recording_match(row):
    """同一录音的同步歌词不依赖发行年份、曲序或专辑名称。"""
    p = row["points"]
    return (
        all(p[k] for k in ("曲名", "歌手", "时长", "版本"))
        and not row.get("edition")
        and "碟号不一致" not in row["conflicts"]
    )


def aligned(local, row):
    """匹配同一录音，允许相同版本标记，拒绝未知发行说明及已知矛盾。"""
    p = row["points"]
    if not p["曲名"] or not p["版本"] or row.get("edition"):
        return False
    if not (p["歌手"] if local.get("artist") else p["专辑"] and row.get("artist")):
        return False
    if any(c.endswith("不一致") for c in row["conflicts"]):
        return False
    if p["时长"]:
        return True
    return bool(p["歌手"] and p["专辑"] and row.get("release"))


def route(rows, reasons, errors, auto):
    """区分需要人作选择的冲突和仍可自动查找的缺项。"""
    if not auto or any(
        reason in ("候选值不一致", "发行版本有分歧") for reason in reasons.values()
    ):
        return "待复核"
    if (
        any(
            r["points"]["曲名"]
            and r["points"]["歌手"]
            and (
                not r["points"]["版本"]
                or r.get("edition")
                or any(c.endswith("不一致") for c in r["conflicts"])
            )
            for r in rows
        )
        and "版本冲突或录音证据不足" in reasons.values()
    ):
        return "待复核"
    if errors:
        return (
            "等待重试"
            if set(errors.values()).intersection(
                {
                    "timeout",
                    "source_rate",
                    "source_unavailable",
                    "source_cooling",
                    "upstream_error",
                    "worker_failed",
                }
            )
            else "来源不可用"
        )
    return (
        "待补查"
        if any(r["points"]["曲名"] and r["points"]["歌手"] for r in rows)
        else "无匹配"
    )
