"""仅复用同发行的专辑证据，资源比较不更改原始内容。"""

import json
from collections import defaultdict

from . import quality


def _key(row):
    return (
        row.get("source"),
        row.get("release"),
        quality.normalize("album", row.get("album", ""))[0],
    )


def credits(db, batch):
    """要求同平台同发行的不同曲目明确署名一致。任何分歧都阻止共享。"""
    groups = defaultdict(lambda: defaultdict(dict))
    for (raw,) in db.execute(
        """SELECT i.candidates FROM batch_items i JOIN tracks t ON t.id=i.track
      WHERE i.batch=? AND t.review=0 AND i.state IN ('成功','待复核','已复核')""",
        (batch,),
    ):
        for row in json.loads(raw):
            if (
                not all(
                    row.get(k)
                    for k in ("source", "release", "album", "albumArtist", "id")
                )
                or row.get("edition")
                or row.get("sharedCredit")
            ):
                continue
            if any(c.endswith("不一致") for c in row.get("conflicts", [])):
                continue
            name = quality.normalize("albumArtist", row["albumArtist"])[0]
            if name:
                groups[_key(row)][name][row["id"]] = row["albumArtist"]
    result = {}
    for key, variants in groups.items():
        if len(variants) == 1:
            songs = next(iter(variants.values()))
            if len(songs) >= 2:
                result[key] = next(iter(songs.values()))
    return result


def apply(rows, index):
    """只补候选缺少的专辑署名，仍须经过正常录音及字段校验。"""
    if index:
        for r in rows:
            if (
                not r.get("albumArtist")
                and r.get("release")
                and (name := index.get(_key(r)))
            ):
                r.update(albumArtist=name, sharedCredit=True)
    return rows


def equivalent(field, values):
    """合并相同正文和时间轴，或经校验且视觉近似的同版封面。"""
    if field == "lyrics":
        return len({tuple(quality.lyric_signature(v)) for v in values}) == 1
    if field != "coverArt":
        return False
    samples = [group[0].get("coverPixels", "") for group in values.values()]
    if any(len(s) != 1536 for s in samples):
        return False
    try:
        pixels = [bytes.fromhex(s) for s in samples]
    except ValueError:
        return False
    if any(len(v) != 768 for v in pixels):
        return False
    ref = pixels[0]
    for s in pixels[1:]:
        diff = [abs(a - b) for a, b in zip(ref, s)]
        if max(diff) > 18 or sum(diff) > 3 * len(diff):
            return False
    return True


def consensus(values):
    """同发行证据一致时允许独立平台多数决定，单平台重复和平台内部矛盾不计票。"""
    rows = [r for group in values.values() for r in group]
    if any(
        not r["points"]["时长"] or not r["points"]["专辑"] or not r["points"]["歌手"]
        for r in rows
    ):
        return []
    if len({r["year"] for r in rows if r.get("year")}) > 1:
        return []
    votes = defaultdict(set)
    for value, group in values.items():
        for row in group:
            votes[row["source"]].add(value)
    for value, group in values.items():
        voters = {src for src, keys in votes.items() if keys == {value}}
        if len(voters) >= 2 and len(voters) * 2 > len(votes):
            return [r for r in group if r["source"] in voters]
    return []
