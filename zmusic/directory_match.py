"""纯离线判定。文件目录和文件名合并为一个来源，不能独立决定发行。"""

import re
from collections import Counter, defaultdict

from . import album_inheritance, album_match, domestic, recognition, rescore, rules
from . import directory_evidence as paths
from .trial_consensus import _add
from .validation_evidence import _position, _same, _usable


def _seconds(r):
    return float(rules.number("duration", r.get("duration", "")) or 0)


def _layout(items, local):
    indexed = {}
    for rows in items:
        if not rows:
            continue
        h = rows[0]
        if h.get("source") in ("netease", "qq") and _same(
            "album", local, {"album": h["title"]}
        ):
            if h["source"] in indexed:
                return
            indexed[h["source"]] = rows
    if len(indexed) != 2:
        return
    first, *a = indexed["netease"]
    second, *b = indexed["qq"]
    if (
        len(a) != len(b)
        or len(a) < 4
        or not _same("year", first, second)
        or not _same("albumArtist", first, second)
    ):
        return

    def pos(r):
        return tuple(int(n or 0) for n in _position(r))

    a.sort(key=pos)
    b.sort(key=lambda r: pos(r)[1])
    prev = (0, 0)
    for n, (x, y) in enumerate(zip(a, b), 1):
        disc, track = pos(x)
        if (
            (disc, track) not in ((prev[0], prev[1] + 1), (prev[0] + 1, 1))
            or not disc
            or not track
            or pos(y) != (disc - 1, n)
            or not _same("title", x, y)
            or not _same("artist", x, y)
            or not _seconds(x)
            or not _seconds(y)
            or abs(_seconds(x) - _seconds(y)) > 1
            or x.get("edition")
            or y.get("edition")
        ):
            return
        prev = disc, track
    if prev[0] >= 2 and all(
        len({t.get("id") for t in rows}) == len(rows) for rows in (a, b)
    ):
        return a


def _disc(sample, result, item, group):
    local = sample["local"]
    tid = str(sample["track"])
    positions = {
        rules.number("discNumber", log["discLayout"][tid])
        for log in item["albums"]
        if tid in log.get("discLayout", {})
    }
    if len(positions) != 1:
        return
    pairs = _layout(group["record"].get("items", []), local)
    n = int(rules.number("track", local.get("track", "")) or 0)
    if not pairs or not 1 <= n <= len(pairs):
        return
    target = pairs[n - 1]
    disc, track = _position(target)
    if disc not in positions or not _same("artist", local, target):
        return
    # 仅在整专双来源逐轨对齐后，用分碟坐标复查指纹。保留原录音指标。
    check = dict(local, title=recognition.album_title(local["title"]), track=track)
    fp = recognition.classify(
        check,
        result.get("byPrint", []),
        recognition.unique_ids(result if "ids" in result else sample),
    )
    matched = [r for r in fp if r.get("releaseMatched")]
    if (
        not matched
        or len({r["id"] for r in fp if r.get("recordingMatched")}) != 1
        or any(_position(r) != (disc, track) for r in matched)
        or any(
            r.get("recordingMatched")
            and _same("album", local, r)
            and not r.get("releaseMatched")
            for r in fp
        )
    ):
        return
    _add(item, sample, "discNumber", disc, "整专双来源曲序 + 指纹", kind="layout")
    item["diagnostic"]["layoutNote"] = (
        f"两平台 {len(pairs)} 首曲名、歌手与时长对齐 · 总序 {n} 对应第 {disc} 碟第 {track} 轨"
    )


def _aligned(group, tid, snapshots, legacy=False):
    # 只在整组唯一映射时评估摘要轨号。真实碟轨及人工保护不可移除。
    songs = group["songs"]
    if len(songs) < 3 or tid not in songs:
        return
    test = {}
    for t, s in songs.items():
        snap = snapshots.get(t, {})
        if legacy and set(snap.get("manual", [])) & {"discNumber", "track"}:
            return
        test[t] = dict(s, title=recognition.album_title(s["title"]))
        if not snap.get("track"):
            test[t].pop("track", None)
        for k in ("track", "discNumber", "year", "albumArtist"):
            if not legacy and k in snap.get("manual", []):
                test[t].pop(k, None)
            elif snap.get(k):
                test[t][k] = snap[k]
    for release in group["record"].get("items", []):
        if not release:
            continue
        hits = album_match.compare(test, release)
        if len(hits) != len(test):
            continue
        coords = {_position(r) for r in hits.values()}
        if len(coords) != len(test) or any(
            not d or not n or "0" in (d, n) for d, n in coords
        ):
            continue
        # 单个非系统性轨号差异不能被整专曲名得分掩盖。
        uncertain = [
            t
            for t, s in songs.items()
            if s.get("track")
            and not snapshots.get(t, {}).get("track")
            and (legacy or "track" not in snapshots.get(t, {}).get("manual", []))
        ]
        conflicts = sum(not _same("track", songs[t], hits[t]) for t in uncertain)
        if conflicts and (len(uncertain) < 3 or conflicts < 0.8 * len(uncertain)):
            continue
        yield hits[tid]


def _title_note(local, rows):
    if not rows:
        return ""
    title = local.get("title", "")
    other = rows[0].get("title", "")
    if re.search(
        r"(?i)live|现场|國語|国语|粤语|伴奏|version|remix|混音", title + " " + other
    ):
        return "语言或版本差异，保留版本限制"
    a, b = (
        paths.key("title", re.sub(r"(?i)^(?:la|le|les|the|a|an)\s+", "", s))
        for s in (title, other)
    )
    if a and a == b:
        return "冠词、重音或标点差异，需核对录音与署名"
    if any(re.search(r"\d{1,2}[:：]\d{2}", s) for s in (title, other)) and re.search(
        r"[一二三四五六七八九十]+[点點]", title + other
    ):
        return "数字与中文时间写法可能不同，需核对同专曲序与时长"
    if len(b) >= 4 and a.startswith(b) and re.search("[一-龥]", title):
        return "疑似双语副题，需核对同专辑曲序"
    return "曲名差异，核对文件身份与标签"


def _alias(group, local, info, diag):
    if (
        not group
        or not diag.get("structure")
        or not info.get("range")
        or info["range"] != paths.span(local.get("album", ""))
    ):
        return False
    if not info.get("track") or not _same("track", info, local):
        return False
    heads = [
        r[0]
        for r in group["record"].get("items", [])
        if r and _same("album", local, {"album": r[0]["title"]})
    ]
    credits = {paths.key("artist", h.get("albumArtist", "")) for h in heads}
    for h in heads:
        m = re.fullmatch(r"(.+?)\s*[（(](.+?)[）)]", h.get("albumArtist", ""))
        if (
            m
            and paths.key("artist", m[1]) == paths.key("artist", info.get("artist", ""))
            and paths.key("artist", m[2]) in credits
        ):
            return True
    return False


def resource_target(sample, result, fields, proof):
    """仅允许用整专确认的同一平台标识重评资源资格。"""
    local = sample["local"]
    rows = [
        r
        for r in rescore.rank(local, sample["old"])
        if all(r.get(k) == proof.get(k) for k in ("source", "release", "id"))
        and _usable(local, r)
        and r["points"]["专辑"]
        and all(
            not r.get(k) or _same(k, r, proof) for k in ("year", "discNumber", "track")
        )
    ]
    return rescore.detail_target(local, rows, fields, domestic.SOURCES)


def _resources(sample, result, item, rows, comparable, info):
    diag = item["diagnostic"]
    fields = set(item["stages"][-1]["reasons"]) & rescore.RESOURCE - set(
        info.get("blocked", [])
    )
    if (
        not fields
        or diag.get("resourceSource")
        or len({r.get("release") for r in comparable}) != 1
    ):
        return
    for row in rows:
        proof = {
            k: row[k]
            for k in ("source", "id", "release", "track", "discNumber", "year")
            if row.get(k)
        }
        if not resource_target(sample, result, fields, proof):
            continue
        diag["directoryTarget"] = proof
        diag["resourceSource"] = row["source"]
        diag["resourceRelease"] = row["release"]
        stored = result.get("resourceProof")
        if not stored:
            diag["resourcePending"] = sorted(fields)
            diag["tags"].append("资源待补取")
        elif all(stored.get(k) == row[k] for k in ("source", "id", "release")):
            for k in fields:
                value = stored.get("values", {}).get(k, "")
                if re.fullmatch("[0-9a-f]{12}", value):
                    _add(
                        item,
                        sample,
                        k,
                        value,
                        "目录定版 · 授权补取",
                        kind="directoryAdded",
                    )
                else:
                    item["stages"][-1]["reasons"][k] = "补取后缺失或未通过校验"
        return


def _directory(sample, result, item, group, snaps, info, legacy=False):
    local = sample["local"]
    diag = item["diagnostic"]

    def same(k, row):
        return bool(
            info.get(k) and row.get(k) and paths.key(k, info[k]) == paths.key(k, row[k])
        )

    if (
        same("title", local)
        and not same("artist", local)
        and _alias(group, local, info, diag)
    ):
        return "跨语言署名、精选年份范围与文件轨号一致"
    if not same("title", local) or not same("artist", local):
        return "歌手或曲名待核对"
    if not info.get("album") or not local.get("album"):
        return "散曲或缺少专辑"
    name = paths.key("album", info["album"])
    base = paths.key("album", local["album"])
    if not base or not (
        base == name
        or (name.startswith(base) and paths.span(info["album"]) and "best" in name)
    ):
        return "专辑目录不符"
    if any(
        info.get(k) and local.get(k) and not _same(k, info, local)
        for k in ("year", "track", "discNumber")
    ):
        return "目录与本地碟轨或年份冲突"
    if not group or local.get("multi"):
        return "缺少独立整专证据"
    ev = group["record"].get("peerEvidence", {})
    if any(
        v
        in {
            "专辑身份冲突",
            "曲目身份或时长冲突",
            "冻结样本变化或受保护",
            "身份缺失或重复",
            *(["碟轨受保护"] if legacy else []),
        }
        for v in ev.get("members", {}).values()
    ):
        return "同专快照存在冲突"
    if diag.get("peerReason") == "候选减少或改值，已隔离":
        return "同专快照存在冲突"
    ids = recognition.unique_ids(result if "ids" in result else sample)
    fp = recognition.classify(local, result.get("byPrint", []), ids)
    recording = [r for r in fp if r.get("recordingMatched")]
    if len({r["id"] for r in recording}) != 1:
        return "录音未唯一确认"
    comparable = [r for r in recording if same("album", r)]
    if not comparable or any(
        not r.get("release")
        or r.get("edition")
        or r.get("blocked")
        or (ids.get("releaseId") and ids["releaseId"] != r.get("release"))
        or any(
            local.get(k) and r.get(k) and not _same(k, local, r)
            for k in ("track", "year", "discNumber")
        )
        for r in comparable
    ):
        return "缺少同名发行佐证"
    rows = list(_aligned(group, str(sample["track"]), snaps, legacy))
    if not rows:
        return "完整曲序未对齐"
    fields = ("albumArtist", "year", "discNumber")
    for row in rows:
        if any(
            info.get(k) and not _same(k, info, row)
            for k in ("year", "track", "discNumber")
        ):
            return "目录与在线碟轨或年份冲突"
        if not any(
            _position(r) == _position(row) and _same("year", r, row) for r in comparable
        ):
            return "发行位置未获佐证"
    for k in fields:
        if k in info.get("blocked", []) or not _same(k, *rows, *comparable):
            continue
        if k == "albumArtist" and (
            not _same("artist", local, *comparable)
            or paths.key("artist", rows[0][k]) != paths.key("artist", local["artist"])
        ):
            continue
        if k != "albumArtist" and rules.validity(k, rows[0][k]) != "有效":
            continue
        _add(
            item,
            sample,
            k,
            rows[0][k],
            "目录 + 整专曲序 + 同录音发行",
            kind="directoryAdded",
        )
    _resources(sample, result, item, rows, comparable, info)
    return "发行与整专曲序一致"


def apply(samples, albums, views, snapshots, stats, legacy=False):
    """独立统计目录、发行和碟轨贡献，保留所有旧判定用于回归比较。"""
    learned = paths.learn(samples)
    folders = defaultdict(set)
    members = defaultdict(list)
    for entry, view in zip(samples, views):
        info = entry["result"].get("directory", {})
        if info.get("group") and info.get("album"):
            members[info["group"]].append((entry, view))
            if legacy or entry["sample"]["album"]:
                folders[info["group"]].add(entry["sample"]["album"])
    reasons = Counter()
    for entry, item in zip(samples, views):
        s, r = entry["sample"], entry["result"]
        diag = item["diagnostic"]
        group = albums.get(s["album"])
        if r.get("status") == "未选中" or r.get("pending") or "supplement" not in diag:
            continue
        info = r.get("directory", {})
        if (
            group
            and item["stages"][-1]["reasons"].get("discNumber") == "分碟与连续编号冲突"
        ):
            _disc(s, r, item, group)
        if "曲名不一致" in item["stages"][-1]["reasons"].values():
            diag["titleNote"] = _title_note(s["local"], r.get("byPrint", []))
            diag["tags"].append("曲名异名待核对")
        if group and not legacy:
            review = album_inheritance.label_review(
                s["local"], info, r.get("byPrint", []), group
            )
            if review:
                diag["labelReview"] = review
                diag["tags"].append("疑似原始标签错误")
        if info:
            diag["directory"] = {
                k: info[k]
                for k in (
                    "artist",
                    "album",
                    "title",
                    "track",
                    "discNumber",
                    "range",
                    "year",
                    "indexLabel",
                )
                if info.get(k)
            }
            if info.get("neighbors"):
                diag["directory"]["同目录曲目"] = str(info["neighbors"])
                diag["directory"]["专辑分组"] = str(info["albumGroups"])
            reason = info.get("error")
            if not reason:
                stats.update(
                    directoryCount=1,
                    directoryArtist=int(bool(info.get("artist"))),
                    directoryAlbum=int(bool(info.get("album"))),
                    fileTrack=int(bool(info.get("track"))),
                )
                pattern = learned.get((info["root"], info["level"]))
                if pattern:
                    diag["pattern"] = "、".join(pattern)
                if len(folders[info["group"]]) > 1 or info.get("mixed"):
                    reason = "同目录多个专辑标识"
                elif (
                    not legacy
                    and not s["album"]
                    and info.get("album")
                    and len(folders[info["group"]]) == 1
                    and (anchor := albums.get(next(iter(folders[info["group"]]))))
                ):
                    reason = album_inheritance.inherit(
                        s, r, item, anchor, members[info["group"]]
                    )
                else:
                    reason = _directory(
                        s, r, item, group, snapshots.get(s["album"], {}), info, legacy
                    )
            diag["directoryReason"] = reason
            reasons[reason] += 1
        if not legacy:
            pending = diag.get("resourcePending", [])
            blocked = set(info.get("blocked", []))
            if diag.get("labelReview"):
                blocked.update(rescore.RESOURCE)
            if pending and blocked:
                remaining = [
                    k
                    for k in pending
                    if k not in blocked and k in item["stages"][-1]["reasons"]
                ]
                if remaining:
                    diag["resourcePending"] = remaining
                else:
                    diag.pop("resourcePending")
                    if "资源待补取" in diag["tags"]:
                        diag["tags"].remove("资源待补取")
            if info and not diag.get("directoryAdded"):
                if reason in {
                    "同目录多个专辑标识",
                    "同目录专辑冲突",
                    "目录与本地碟轨或年份冲突",
                    "目录与在线碟轨或年份冲突",
                    "同专快照存在冲突",
                    "专辑目录不符",
                }:
                    diag["tags"].append("目录证据冲突")
                elif reason not in {"发行与整专曲序一致", "同目录发行交叉确认"}:
                    diag["tags"].append("目录证据不足")
        for k, label in (
            ("grouped", "发行分组贡献"),
            ("layout", "碟轨映射贡献"),
            ("directoryAdded", "目录贡献"),
        ):
            stats[k] += len(diag.get(k, []))
            if diag.get(k):
                diag["tags"].append(label)
        if info and not diag.get("directoryAdded"):
            diag["tags"].append(
                "目录一致无新增"
                if reason in {"发行与整专曲序一致", "同目录发行交叉确认"}
                else "目录待核对"
            )
    return reasons
