"""验证层的发行共有字段和同版封面。所有判断仅使用冻结数据。"""

from collections import defaultdict

from . import domestic, recognition, rescore, rules
from .validation_evidence import _duration_notes, _norm, _position, _same


def _title(row):
    text = row.get("title", "")
    return _norm("title", {"title": text.translate(str.maketrans("[]", "()"))})


def _match(group, sample, editions, release):
    head, *rows = release
    local = sample["local"]
    summary = group["songs"].get(str(sample["track"]), {})
    if (
        head.get("source") not in domestic.SOURCES
        or not head.get("id")
        or not _same("album", local, *editions, {"album": head["title"]})
        or not _same("track", summary, local, *editions)
        or not _same("artist", summary, local)
        or not _same("album", summary, local)
        or _title(summary) != _title(local)
        or any(
            summary.get(k)
            and not _same(k, summary, head if k == "year" else editions[0])
            for k in ("year", "discNumber")
        )
        or not any(_same("year", head, e) for e in editions)
        or local.get("year")
        and not _same("year", head, local)
        or not _same("discNumber", *editions)
    ):
        return
    # 在线曲目必须逐碟连续且无重复映射。额外本地曲目不用于推断总碟数。
    layout = defaultdict(set)
    if (
        len(rows) < 5
        or len({r.get("id") for r in rows}) != len(rows)
        or any(
            not r.get("id")
            or r.get("source") != head["source"]
            or r.get("release") != head["id"]
            for r in rows
        )
        or sum(_title(r) == _title(local) for r in rows) != 1
    ):
        return
    for r in rows:
        disc, track = _position(r)
        if (
            not disc.isdecimal()
            or not track.isdecimal()
            or not int(disc)
            or not int(track)
        ):
            return
        layout[int(disc)].add(int(track))
    if (
        sum(map(len, layout.values())) != len(rows)
        or max(layout) != len(layout)
        or any(max(seq) != len(seq) for seq in layout.values())
    ):
        return
    for r in rows:
        if _position(r) != _position(editions[0]):
            continue
        if (
            not _title(local)
            or _title(r) != _title(local)
            or r.get("year")
            and not _same("year", head, r)
            or not _same("album", r, local)
            or not any(
                all(a.get(k) == r[k] for k in ("source", "id", "release"))
                and _same("artist", r, a)
                and _title(a) == _title(r)
                for a in sample["old"]
            )
        ):
            return
        ranked = rescore.rank(local, [r])
        if (
            not ranked
            or ranked[0].get("edition")
            or not ranked[0]["points"]["版本"]
            or any(
                c.endswith("不一致")
                and c not in {"曲名不一致", "歌手不一致", "时长不一致"}
                for c in ranked[0]["conflicts"]
            )
        ):
            return
        offset = 0
        if not ranked[0]["points"]["时长"]:
            offset = _duration_notes(group["songs"], rows, summary)
            x, y = (
                float(rules.number("duration", s.get("duration", "")) or 0)
                for s in (local, r)
            )
            if (
                not offset
                or abs(offset) > 8
                or not x
                or not y
                or abs(x - y - offset) > 1
            ):
                return
        artist = _norm("artist", local)
        foreign = _norm("artist", r)
        if not artist or not foreign or "|" in artist + foreign:
            return
        if artist != foreign:
            credits = {_norm("albumArtist", e) for e in editions}
            if (
                credits != {artist, foreign}
                or _norm("albumArtist", head) != foreign
                or not _same("artist", local, *editions)
                or any(_norm("artist", other) != foreign for other in rows)
            ):
                return
        return (head["source"], head["id"], artist, foreign), offset


def common_fields(samples, albums, views, *, grouped=False):
    """只确认全部可比发行共有、且有外部曲目表佐证的字段。别名限当前专辑。"""
    aliases = defaultdict(set)
    proposals = defaultdict(list)
    for index, (entry, item) in enumerate(zip(samples, views)):
        s, result = entry["sample"], entry["result"]
        local = s["local"]
        group = albums.get(s["album"])
        if (
            not group
            or local.get("multi")
            or result.get("pending")
            or result.get("status") == "未选中"
            or not (
                item["diagnostic"]["hints"].get("discNumber")
                or grouped
                and item["diagnostic"].get("common")
            )
        ):
            continue
        ids = recognition.unique_ids(result if "ids" in result else s)
        fp = recognition.classify(local, result.get("byPrint", []), ids)
        editions = [r for r in fp if r.get("releaseMatched")]
        if (
            len({r["release"] for r in editions}) < 2
            or len({r["id"] for r in editions}) != 1
            or any(r.get("blocked") for r in editions)
            or any(
                r.get("recordingMatched")
                and not r.get("releaseMatched")
                and not (
                    grouped
                    and r.get("album")
                    and "专辑不一致" in r["conflicts"]
                    and "轨号不一致" in r["conflicts"]
                    and not _same("album", local, r)
                    and r.get("track")
                    and r.get("year")
                    and _same("year", *editions)
                    and not _same("year", editions[0], r)
                    and not ids.get("releaseId")
                )
                for r in fp
            )
        ):
            continue
        for release in group["record"].get("items", []):
            if release and (match := _match(group, s, editions, release)):
                key, offset = match
                aliases[s["album"], key].add(editions[0]["id"])
                if item["diagnostic"]["hints"].get("discNumber"):
                    proposals[index].append((key, offset, editions))
    for index, options in proposals.items():
        s = samples[index]["sample"]
        choices = [
            option
            for option in options
            if option[0][2] == option[0][3] or len(aliases[s["album"], option[0]]) >= 3
        ]
        if not choices:
            continue
        key, offset, editions = min(
            choices, key=lambda option: (abs(option[1]), option[0])
        )
        row = editions[0]
        item = views[index]
        diag = item["diagnostic"]
        same_year = _same("year", *editions)
        diag["structure"] = f"{key[0]} 曲目表与多个发行同轨、同碟" + (
            "、同年" if same_year else "，年份待核对"
        )
        if key[2] != key[3]:
            diag["structure"] += (
                f" · 同专辑 {len(aliases[s['album'], key])} 条录音佐证跨语言署名"
            )
        if offset:
            diag["structure"] += f" · 排除本曲后时长偏差 {offset:+.1f} 秒"
        for field in ("discNumber", "year") if same_year else ("discNumber",):
            if rules.validity(field, row[field]) == "有效":
                _add(item, s, field, row[field], "多发行共有 · " + key[0])
        if grouped and diag.get("common"):
            diag["grouped"] = list(diag["common"])
            diag["structure"] += " · 异专辑、异年且异轨的发行仅作反证"
        if offset and diag.get("common"):
            diag["tags"].append("时长补偿佐证")


def _add(item, s, field, value, source, *, kind=None):
    final = item["stages"][-1]
    local = s["local"]
    if (
        field not in final["reasons"]
        or field not in local["missing"]
        or field in local["manual"]
        or local.get(field)
        or final["reasons"][field] in {"候选值不一致", "已有值或受保护"}
        or (final["reasons"][field] == "分碟与连续编号冲突" and kind != "layout")
    ):
        return
    diag = item["diagnostic"]
    final["values"][field] = value
    final["sources"][field] = source
    final["reasons"].pop(field)
    diag["hints"].pop(field, None)
    diag["supplement"][field] = value
    diag.setdefault(
        kind or ("common" if field != "coverArt" else "sharedCover"), []
    ).append(field)
    final["conflicts"] = sorted(set(final["conflicts"]) - {field})
    prior = item["stages"][-2]["values"]
    final["added"] = sorted(final["values"].keys() - prior.keys())
    final["lost"] = sorted(prior.keys() - final["values"].keys())
    item["gained"] = sorted(final["values"].keys() - item["stages"][0]["values"].keys())


def covers(samples, views):
    """同任务内按平台、发行及本地专辑复用唯一已校验封面摘要，歌词不共享。"""
    cache = defaultdict(set)
    waiting = []
    for entry, item in zip(samples, views):
        sample = entry["sample"]
        diag = item["diagnostic"]
        release = diag.get("resourceRelease")
        if not release or not sample["album"] or not sample["local"].get("album"):
            continue
        key = (
            sample["album"],
            diag["resourceSource"],
            release,
            _norm("album", sample["local"]),
        )
        if art := diag.get("supplement", {}).get("coverArt"):
            cache[key].add(art)
        if "coverArt" in diag.get("resourcePending", []):
            waiting.append((key, sample, item))
    for key, sample, item in waiting:
        if len(cache[key]) != 1:
            continue
        diag = item["diagnostic"]
        _add(item, sample, "coverArt", next(iter(cache[key])), "同版封面 · " + key[1])
        if diag.get("sharedCover"):
            diag["resourcePending"].remove("coverArt")
            if not diag["resourcePending"]:
                diag.pop("resourcePending")
                diag["tags"].remove("资源待补取")
