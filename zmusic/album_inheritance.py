"""仅用同目录的独立发行证据复核无专辑标识的冻结样本。"""

import re

from . import directory_evidence as paths
from . import identifiers, rules
from .trial_consensus import _add
from .validation_evidence import _same


def _title(row):
    return paths.key("title", row.get("title", "")).replace("妳", "你")


def _close(*rows):
    seconds = [
        float(rules.number("duration", r.get("duration", "")) or 0) for r in rows
    ]
    return min(seconds) > 0 and max(seconds) - min(seconds) <= 3


def _agrees(rows, keys):
    return all(
        _same(k, *[r for r in rows if r.get(k)])
        for k in keys
        if any(r.get(k) for r in rows)
    )


def inherit(sample, result, item, group, members):
    """验证目录假设。只有两首独立曲目指向同一发行时才允许比较跨平台署名。"""
    info = result["directory"]
    local = sample["local"]
    artist = paths.key("artist", info.get("artist", ""))
    title = _title(local)
    if (
        not artist
        or not title
        or title != _title(info)
        or not _same("artist", local, info)
        or local.get("album")
        or local.get("albumId") not in (None, "", "0")
        or local.get("multi")
        or info.get("albumGroups", 0) > 1
        or "album" in info.get("blocked", [])
        or "album" in local["manual"]
        or "album" not in local["missing"]
    ):
        return "目录缺少可靠专辑锚点"
    releases = set()
    donors = set()
    covers = set()
    verified_art = set()
    for e, view in members:
        s = e["sample"]
        if not s["album"]:
            continue
        directory = e["result"]["directory"]
        if (
            directory.get("mixed")
            or directory.get("albumGroups", 0) > 1
            or not _same("album", info, directory, s["local"])
        ):
            return "同目录专辑冲突"
        proof = e["result"].get("resourceProof", {})
        diag = view["diagnostic"]
        if not proof.get("release") or not proof.get("id") or not proof.get("source"):
            continue
        releases.add((proof["source"], proof["release"]))
        if (diag.get("resourceSource"), diag.get("resourceRelease")) != (
            proof["source"],
            proof["release"],
        ):
            continue
        donors.add((proof["id"], _title(s["local"])))
        art = proof.get("values", {}).get("coverArt", "")
        if (
            art
            and art == diag.get("supplement", {}).get("coverArt")
            and re.fullmatch("[0-9a-f]{12}", art)
        ):
            verified_art.add(proof["id"])
        if art:
            covers.add(art)
    if len(releases) != 1 or any(len({d[i] for d in donors}) < 2 for i in (0, 1)):
        return "同目录独立发行证据不足"
    source, release = next(iter(releases))
    hits = [
        r
        for r in sample["old"]
        if r.get("source") == source
        and r.get("release") == release
        and _title(r) == title
    ]
    tables = [
        rows
        for rows in group["record"].get("items", [])
        if rows
        and rows[0].get("source") in ("qq", "netease")
        and rows[0]["source"] != source
        and _same("album", info, {"album": rows[0]["title"]})
    ]
    fp = [
        r
        for r in result.get("byPrint", [])
        if 0.95 <= (r.get("similarity") or 0) <= 1
        and _same("album", info, r)
        and _title(r) == title
    ]
    if len(hits) != 1 or len(tables) != 1 or len(fp) != 1:
        return "跨平台同名发行未唯一确认"
    head, *tracks = tables[0]
    matches = [r for r in tracks if _title(r) == title]
    if (
        len(matches) != 1
        or not head.get("id")
        or any(
            r.get("source") != head["source"] or r.get("release") != head["id"]
            for r in tracks
        )
    ):
        return "独立曲目表未唯一确认"
    song, online, recording = matches[0], hits[0], fp[0]
    ids = result.get("ids", sample.get("ids", {}))
    verified = identifiers.extract(
        {"recording": recording.get("id"), "releaseId": recording.get("release")}
    )
    if (
        len(verified) != 2
        or any(
            src.get(k) and src[k] != value
            for src in ids.values()
            for k, value in verified.items()
        )
        or any(
            r.get("edition") or r.get("blocked") or not r.get("id")
            for r in (song, online, recording)
        )
        or not recording.get("release")
        or not _same("album", info, online, recording)
        or not _same("artist", online, song, recording)
        or artist not in paths.key("artist", song["artist"]).split("|")
        or not _same("albumArtist", head, recording, {"albumArtist": info["artist"]})
        or not _same("year", head, recording)
        or rules.validity("year", head["year"]) != "有效"
        or not _same("track", song, recording)
        or not _close(local, song, online, recording)
        or not _agrees(
            [info, local, online, song, recording],
            ("year", "track", "discNumber", "albumArtist"),
        )
    ):
        return "发行署名、版本、碟轨或时长未通过"
    fields = dict(
        album=head["title"], albumArtist=head["albumArtist"], year=head["year"]
    )
    if len(covers) == 1 and len(verified_art) >= 2 and not result.get("resourceProof"):
        fields["coverArt"] = next(iter(covers))
    for key, value in fields.items():
        if key not in info.get("blocked", []):
            _add(
                item,
                sample,
                key,
                value,
                "同目录发行 + 跨平台曲目表 + 指纹",
                kind="directoryAdded",
            )
    return "同目录发行交叉确认"


def label_review(local, info, rows, group):
    """只提供标签核对提示，禁止据此迁移其他曲目的资料。"""
    fp = [
        r
        for r in rows
        if 0.95 <= (r.get("similarity") or 0) <= 1
        and _same("album", local, r)
        and _same("artist", local, r)
        and _close(local, r)
    ]
    if len({r.get("id") for r in fp}) != 1 or len({_title(r) for r in fp}) != 1:
        return
    target = fp[0]
    if not _title(target) or _title(target) == _title(local) or not _title(local):
        return
    sources = set()
    for table in group["record"].get("items", []):
        if not table or not _same("album", local, {"album": table[0]["title"]}):
            continue
        a, b = (
            [r for r in table[1:] if _title(r) == _title(t)] for t in (local, target)
        )
        if (
            len(a) == len(b) == 1
            and _same("artist", a[0], b[0], local)
            and _same("track", target, b[0])
            and _close(local, b[0])
            and not _close(local, a[0])
            and not b[0].get("edition")
        ):
            sources.add(table[0].get("source"))
    if {"netease", "qq"} <= sources:
        return f"文件名曲名 {info.get('title') or '未知'} · 标签 {local['title']}（{local.get('duration')} 秒） · 指纹 {target['title']}（第 {target['track']} 轨，{target.get('duration')} 秒） · 两个平台的曲目表支持指纹曲名，需人工核对"
