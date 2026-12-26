"""验证任务的录音、发行与字段复核。只读候选，联网与离线共用。"""

import re
import unicodedata

from . import identifiers, quality, rescore, rules

MIN_SIMILARITY = 0.9
_MONTHS = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二"]
_PUNCT = str.maketrans("[]‧–—‐‑", "()·----")
_OT = re.compile(r"(?i)\s+OT\s*[:：]\s*(.+)$")
_REPEATED = re.compile(
    r"(?i)(朋友版|国语版|粤语版|现场版|混音版|原声版|伴奏版)\s*\(\s*\1\s*\)$"
)


def unique_ids(result):
    """仅返回来源间无分歧的标识。"""
    values = {}
    for src in result.get("ids", {}).values():
        for k, v in src.items():
            values.setdefault(k, set()).add(v)
    return {k: next(iter(v)) for k, v in values.items() if len(v) == 1}


def _key(field, value):
    text = unicodedata.normalize("NFKC", value).translate(_PUNCT)
    if field == "album":
        return re.sub(
            r"(?<![零〇一二三四五六七八九十百\d])(十二|十一|十|[一二三四五六七八九])(?=月)",
            lambda m: str(_MONTHS.index(m[1]) + 1),
            text,
        )
    if field == "title":
        text = _REPEATED.sub(r"\1", text)
    return unicodedata.normalize(
        "NFC",
        re.sub(
            r"(?<=[a-zA-Z])[\u0300\u0301\u0302\u0303\u0308\u030a\u0327]+",
            "",
            unicodedata.normalize("NFD", text),
        ),
    )


def album_title(value):
    """整专已独立对齐时使用的曲名键，禁止剥离带版本说明的 OT 后缀。"""
    from .matching import VERSION

    text = _REPEATED.sub(r"\1", unicodedata.normalize("NFKC", value))
    suffix = _OT.search(text)
    if suffix and not VERSION.search(suffix[1]):
        return text[: suffix.start()].strip() or value
    return text


def _aliases(local, rows):
    # 同一录音另有匹配本地歌手的署名，且其余录音要素完全一致，才允许别名比较。
    return {
        r["id"]
        for r in rows
        if r.get("artist")
        and local.get("artist")
        and quality.normalize("artist", r["artist"])[0]
        == quality.normalize("artist", local["artist"])[0]
        and all(r["points"][k] for k in ("曲名", "歌手", "时长", "版本"))
        and not r.get("edition")
        and MIN_SIMILARITY <= r.get("similarity", 1) <= 1
    }


def _compare(local, row, ids, aliases):
    # 只对本来未对齐的字段扩展比较，避免破坏原有的歌手前缀和曲序规则。
    left, right = dict(local), dict(row)
    for key, label in (("title", "曲名"), ("album", "专辑"), ("artist", "歌手")):
        if row["points"][label] or not local.get(key) or not row.get(key):
            continue
        a, b = (_key(key, x[key]) for x in (local, row))
        if (
            key == "artist"
            and row["id"] in aliases
            and row["points"]["专辑"]
            and all("|" not in quality.normalize("artist", name)[0] for name in (a, b))
        ):
            a = b
        # OT 说明只有在独立录音标识一致时才可去掉，版本词保留。
        if (
            key == "title"
            and ids.get("recording") == row["id"]
            and row["points"]["版本"]
        ):
            a, b = album_title(a), album_title(b)
        if (a, b) != (local[key], row[key]):
            left[key], right[key] = a, b
    if left == local and right == row:
        return row
    ranked = rescore.rank(left, [right])
    if not ranked:
        return row
    scored = ranked[0]
    changes = [
        k
        for k in ("曲名", "专辑", "歌手")
        if scored["points"][k] and not row["points"][k]
    ]
    if not changes:
        return row
    for key in ("title", "artist", "album"):
        if key in row:
            scored[key] = row[key]
    scored["normalized"] = changes
    return scored


def _recording_error(local, row, ids):
    p = row["points"]
    if not identifiers.extract({"recording": row["id"]}):
        return "录音标识无效"
    if ids.get("recording") and ids["recording"] != row["id"]:
        return "录音标识冲突"
    if not MIN_SIMILARITY <= row.get("similarity", 1) <= 1:
        return "指纹相似度不足"
    if not p["版本"] or row.get("edition"):
        return "录音版本冲突"
    if not p["曲名"]:
        return "曲名不一致"
    if not (p["歌手"] if local.get("artist") else p["专辑"] and row.get("artist")):
        return "歌手身份不一致或缺少佐证"
    if not p["时长"]:
        return "时长超出范围或缺失"
    return ""


def _release_error(local, row, ids):
    if not identifiers.extract({"releaseId": row.get("release")}):
        return "发行标识缺失或无效"
    if ids.get("releaseId") and ids["releaseId"] != row["release"]:
        return "发行标识冲突"
    if not rescore.aligned(local, row):
        return "发行冲突 · " + (
            "、".join(c for c in row["conflicts"] if c.endswith("不一致"))
            or "碟号证据不足"
        )
    if local.get("album") and not row["points"]["专辑"]:
        return "发行专辑证据不足"
    return ""


def classify(local, rows, ids):
    """重算验证候选。录音可独立确认，发行必须唯一且有独立佐证。"""
    derived = {"rejected", "recordingMatched", "releaseMatched", "normalized"}
    clean = [{k: v for k, v in r.items() if k not in derived} for r in rows]
    clean.sort(key=lambda r: r.get("similarity", 1), reverse=True)
    initial = rescore.rank(local, clean)
    aliases = _aliases(local, initial)
    ranked = [_compare(local, r, ids, aliases) for r in initial]
    recordings, releases = set(), set()
    for row in ranked:
        error = _recording_error(local, row, ids)
        if not error:
            row["recordingMatched"] = True
            recordings.add(row["id"])
            error = _release_error(local, row, ids)
            if not error:
                row["releaseMatched"] = True
                releases.add(row["release"])
        if error:
            row["rejected"] = error
    for row in ranked:
        if row.get("recordingMatched") and len(recordings) != 1:
            row["rejected"] = "录音歧义"
        elif row.get("releaseMatched"):
            if len(releases) != 1:
                row["rejected"] = "发行版本歧义"
            elif not ids.get("releaseId") and not (
                row["points"]["专辑"]
                and any(
                    local.get(k)
                    and row.get(k)
                    and k not in row["blocked"]
                    and rules.number(k, local[k]) == rules.number(k, row[k])
                    and rules.number(k, row[k]) not in ("", "0")
                    for k in ("year", "track")
                )
            ):
                row["rejected"] = "发行缺少独立佐证"
    return sorted(ranked, key=lambda r: r["score"], reverse=True)


def diagnosis(local, rows, targets):
    """仅对同一录音下全部可比发行一致的有效碟号给出复核提示。"""
    matches = [r for r in rows if r.get("recordingMatched")]
    recordings = {r["id"] for r in matches}
    candidates = [r for r in matches if r.get("releaseMatched")]
    releases = {r["release"] for r in candidates}
    note = {"recordings": len(recordings), "releases": len(releases), "hints": {}}
    if len(recordings) != 1:
        note["status"] = (
            "录音歧义"
            if recordings
            else (rows[0]["rejected"] if rows else "无可用元数据")
        )
    elif any(not r.get("rejected") for r in candidates):
        note["status"] = "发行确定"
    elif len(releases) > 1:
        note["status"] = "录音确认 · 多个发行"
        discs = {
            rules.number("discNumber", r.get("discNumber", "")) for r in candidates
        }
        if (
            len(discs) == 1
            and not discs.intersection({"", "0"})
            and all(
                r["points"]["专辑"] and "discNumber" not in r["blocked"]
                for r in candidates
            )
            and "discNumber" in targets
            and "discNumber" in local.get("missing", [])
            and not local.get("discNumber")
            and "discNumber" not in local.get("manual", [])
        ):
            note["hints"]["discNumber"] = next(iter(discs))
    else:
        note["status"] = "录音确认 · " + (candidates or matches)[0]["rejected"]
    return note
