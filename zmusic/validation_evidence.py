"""验证专用的交叉核对。只读已采集证据，不参与正式资料写入。"""

import re
from collections import defaultdict
from statistics import median

from . import album_match, domestic, identifiers, quality, recognition, rescore, rules


def _norm(key, row):
    value = row.get(key, "")
    if key == "album":
        value = value.replace("–", "-").replace("—", "-")
    return quality.normalize(key, value)[0]


def _same(key, *rows):
    values = {_norm(key, row) for row in rows}
    return len(values) == 1 and not values.intersection({"", "0"})


def _position(row):
    return tuple(_norm(k, row) for k in ("discNumber", "track"))


def _duration_notes(songs, rows, exclude=None):
    # 仅使用唯一碟轨且曲名一致的锚点，偏移量不参与录音判定。
    def index(seq):
        groups = defaultdict(list)
        for row in seq:
            pos = _position(row)
            if pos[1] and row.get("duration"):
                groups[pos].append(row)
        return groups

    left, right = index(songs.values()), index(rows)
    if len({k[0] for k in right}) == 1 and all(not k[0] for k in left):
        right = {("", t): v for (_, t), v in right.items()}
    deltas = []
    for key in left.keys() & right.keys():
        if len(left[key]) != 1 or len(right[key]) != 1:
            continue
        a, b = left[key][0], right[key][0]
        if a is exclude or not _same("title", a, b):
            continue
        x, y = (float(rules.number("duration", r["duration"]) or 0) for r in (a, b))
        if x and y:
            deltas.append(x - y)
    if len(deltas) >= 5:
        offset = median(deltas)
        support = sum(abs(d - offset) <= 1 for d in deltas)
        if abs(offset) > 2 and support >= 0.75 * len(deltas):
            if exclude is not None:
                return offset
            return f"本地减在线 {offset:+.1f} 秒，{support}/{len(deltas)} 个同名同轨锚点，仅供核对"


def valid_snapshot(song, local):
    """只接受可核对身份的同专曲目，缺轨号与空记录严格区分。"""
    return (
        all(_same(k, song, local) for k in ("title", "artist", "album"))
        and all(
            not song.get(k) or not local.get(k) or _same(k, song, local)
            for k in ("year", "discNumber")
        )
        and bool(local.get("duration"))
        and abs(
            float(rules.number("duration", local["duration"]) or 0)
            - float(rules.number("duration", song.get("duration", "")) or 0)
        )
        <= 2
        and float(rules.number("duration", local["duration"]) or 0) > 2
    )


def inspect_album(songs, items, snapshots, notes, *, historical=False):
    """对组合规则做旁路评估，缺少两个快照时只给诊断，不采纳字段。"""
    if offset := _duration_notes(songs, items[1:]):
        notes["offset"] = offset
    weak = {
        t
        for t, s in snapshots.items()
        if t in songs
        and (historical or valid_snapshot(songs[t], s))
        and songs[t].get("track")
        and not s.get("track")
        and "track" not in s.get("manual", [])
    }
    notes["combinedAccepted"] = False
    if not weak or len(songs) < 3 or notes.get("status") == "命中":
        return {}
    test = {}
    for tid, song in songs.items():
        s = dict(song, title=recognition.album_title(song.get("title", "")))
        if tid in weak or tid not in snapshots:
            s.pop("track", None)
        elif snapshots[tid].get("track"):
            s["track"] = snapshots[tid]["track"]
        test[tid] = s
    hits = album_match.compare(test, items)
    if len(hits) != len(songs):
        return {}
    positions = {_position(r) for r in hits.values()}
    if len(positions) != len(hits) or any(
        not d or not t or "0" in (d, t) for d, t in positions
    ):
        return {}
    uncertain = weak | (songs.keys() - snapshots.keys())
    conflicts = {
        t
        for t in uncertain
        if songs[t].get("track") and not _same("track", songs[t], hits[t])
    }
    if len(conflicts) < 0.8 * len(uncertain):
        return {}
    passed = len(conflicts & weak) >= 2
    notes["combined"] = (
        f"组合对齐 {len(hits)}/{len(songs)} 首，摘要轨号冲突 {len(conflicts)} 首，快照佐证 {len(conflicts & weak)} 首"
    )
    notes["combinedAccepted"] = passed
    if not passed:
        return {}
    for t, r in hits.items():
        if test[t]["title"] != songs[t]["title"]:
            r["albumTitleProof"] = True
    return hits


def _bridge(local, row, fp):
    # 受限的跨语种精选集：本地与外部都须明确标明同一时间范围及精选属性。
    def span(r):
        text = r.get("album", "")
        match = re.search(r"(?<!\d)(\d{4})\s*[-–—]\s*(\d{4})(?!\d)", text)
        if match and re.search(r"(?i)\bbest\b|ベスト|精选|精選", text):
            return match.groups()

    return (
        span(local)
        and span(local) == span(row)
        and _norm("artist", local) in _norm("album", local)
        and sorted(re.findall(r"[a-z]+", fp["artist"].lower()))
        == sorted(w for w in re.findall(r"[a-z]+", fp["album"].lower()) if w != "best")
        and len(re.findall(r"[a-z]+", fp["artist"].lower())) >= 2
        and _same("album", row, fp)
        and _same("track", local, row, fp)
        and _same("artist", local, row)
        and not _same("artist", local, fp)
        and _norm("albumArtist", fp) == _norm("artist", local)
        and "|" not in _norm("artist", local)
        and "|" not in _norm("artist", fp)
        and _same("year", row, fp)
        and _same("discNumber", row, fp)
    )


def _usable(local, row):
    return (
        row.get("release")
        and not row.get("edition")
        and not row.get("rejected")
        and all(row["points"][k] for k in ("曲名", "歌手", "时长", "版本"))
        and not any(
            x.endswith("不一致") and x != "专辑不一致" for x in row["conflicts"]
        )
        and not row["blocked"].keys() & {"track", "discNumber", "year"}
    )


def _alias_candidates(local, rows, fp):
    matches = []
    for b in fp:
        if (
            b.get("rejected") != "歌手身份不一致或缺少佐证"
            or not b.get("artist")
            or not b.get("album")
            or not b["points"]["时长"]
            or not b["points"]["版本"]
            or b.get("edition")
            or not identifiers.extract({"releaseId": b.get("release")})
            or b.get("blocked")
            or any(
                c in b["conflicts"] for c in ("轨号不一致", "碟号不一致", "年份不一致")
            )
        ):
            continue
        for a in rows:
            if _bridge(local, a, b):
                matches.append((a, b))
    return matches


def correlate(local, rows, fp, diag):
    """独立来源只佐证明示字段。相同录音的多个发行不能互相充当独立来源。"""
    if local.get("multi") or not local.get("artist") or not local.get("album"):
        return {}
    candidates = [
        r for r in rows if r["source"] in domestic.SOURCES and _usable(local, r)
    ]
    result = {}
    if fp and not diag["recordings"]:
        matches = _alias_candidates(local, candidates, fp)
        if matches:
            diag["alias"] = (
                "同曲、同轨、同年份区间，歌手与发行署名存在跨语言对应，需复核"
            )
            if (
                len(
                    {
                        (b["id"], b["release"], _position(b), b["year"])
                        for a, b in matches
                    }
                )
                == 1
            ):
                a, b = matches[0]
                for k in ("discNumber", "year"):
                    if all(
                        _same(k, b, r)
                        for r in candidates
                        if _same("album", r, b) and r.get(k)
                    ):
                        result[k] = (b[k], a["source"])
    if diag["recordings"] != 1:
        return result
    editions = [r for r in fp if r.get("releaseMatched")]
    if not editions or not all(r["points"]["专辑"] for r in editions):
        return {}
    support = [
        a
        for a in candidates
        if a["points"]["专辑"]
        and _same("album", a, *editions)
        and _same("track", a, *editions)
        and _same("year", a, *editions)
    ]
    if support:
        diag["support"] = sorted({a["source"] for a in support})
    for k in ("discNumber", "albumArtist", "year"):
        if not _same(k, *editions) or any(k in r["blocked"] for r in editions):
            continue
        related = [a for a in candidates if a["points"]["专辑"] and a.get(k)]
        if not related or not _same(k, *editions, *related):
            continue
        sources = {
            a["source"]
            for a in support
            if a.get(k) and not a.get("sharedCredit") and not a.get("sharedYear")
        }
        if sources:
            result[k] = (editions[0][k], "、".join(sorted(sources)))
    return result


def resource_target(sample, result, remaining):
    """只为指纹定版且已有平台标识的单曲选择可补取资源，不按关键词重搜。"""
    local = sample["local"]
    rows = rescore.rank(local, sample["old"])
    checks = recognition.classify(
        local,
        result.get("byPrint", []),
        recognition.unique_ids(result if "ids" in result else sample),
    )
    editions = [r for r in checks if not r.get("rejected")]
    if not editions:
        return None
    eligible = [
        r
        for r in rows
        if r.get("release")
        and _usable(local, r)
        and r["points"]["专辑"]
        and _same("album", r, *editions)
        and all(
            not r.get(k) or not b.get(k) or _same(k, r, b)
            for k in ("track", "discNumber", "year")
            for b in editions
        )
    ]
    return rescore.detail_target(local, eligible, remaining, domestic.SOURCES)


def supplement(sample, result, initial, fp, diag, stage, log):
    """独立列出验证层字段与依据，保留四阶段原始值用于差异审计。"""
    local = sample["local"]
    reasons = stage["reasons"]
    remaining = set(reasons) & set(local["missing"]) - set(local["manual"])
    if reasons.get("lyrics") == "纯音乐":
        remaining.discard("lyrics")
    remaining = {k for k in remaining if not local.get(k)}
    extra = {}
    anchors = recognition.unique_ids(result if "ids" in result else sample)
    usable_fp = [
        b
        for b in fp
        if not anchors.get("releaseId") or b.get("release") == anchors["releaseId"]
    ]
    proof = correlate(local, initial, usable_fp, diag)
    for k, (value, source) in proof.items():
        if k in remaining and reasons[k] not in (
            "分碟与连续编号冲突",
            "候选值不一致",
            "已有值或受保护",
        ):
            extra[k] = value
            stage["sources"][k] = source + " + 指纹"
    for k in diag["hints"]:
        if k in remaining and reasons[k] != "分碟与连续编号冲突":
            reasons[k] = "多发行碟号一致，缺少独立佐证"
    resources = remaining & rescore.RESOURCE
    if resources and (target := resource_target(sample, result, resources)):
        stored = result.get("resourceProof", {})
        diag["resourceSource"] = target["source"]
        diag["resourceRelease"] = target["release"]
        if (
            stored.get("id") == target["id"]
            and stored.get("source") == target["source"]
            and stored.get("release") == target["release"]
        ):
            for k in resources:
                if re.fullmatch("[a-f0-9]{12}", stored.get("values", {}).get(k, "")):
                    extra[k] = stored["values"][k]
                    stage["sources"][k] = target["source"] + " · 授权补取"
                else:
                    reasons[k] = "补取后缺失或未通过校验"
        else:
            diag["resourcePending"] = sorted(resources)
    for k in extra:
        reasons.pop(k, None)
    diag["supplement"] = extra
    diag["tags"] = [
        label
        for label, ok in (
            ("多来源一致候选", proof.keys() & extra.keys()),
            ("多发行字段一致", diag["hints"]),
            ("歌手别名待验证", diag.get("alias")),
            (
                "整专轨号异常",
                any(a.get("weakTracks") or a.get("combined") for a in log),
            ),
            ("整专时长系统性偏差", any(a.get("offset") for a in log)),
            (
                "有候选但证据不足",
                any(
                    k not in rescore.RESOURCE and any(r.get(k) for r in fp + initial)
                    for k in reasons
                ),
            ),
            ("资源待补取", diag.get("resourcePending")),
        )
        if ok
    ]
    stage["values"].update(extra)
