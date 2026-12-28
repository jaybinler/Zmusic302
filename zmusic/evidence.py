"""仅复用同发行的专辑证据，资源比较不更改原始内容。"""

import json
import re
import unicodedata
from collections import defaultdict

from . import quality, rules


class ResourceDigest(str):
    """只在离线验证中使用。按内容摘要去重，携带导出时的资源校验结果。"""

    def __new__(cls, metadata):
        obj = super().__new__(cls, metadata["digest"])
        obj.metadata = metadata
        return obj

    def __getnewargs__(self):
        return (self.metadata,)


def _key(row):
    return (
        row.get("source"),
        row.get("release"),
        quality.normalize("album", row.get("album", ""))[0],
    )


def credits(db, batch):
    """同平台、发行 ID、专辑名下汇总原始署名和年份。冲突或重复录音不贡献额外票数。"""
    groups = defaultdict(lambda: defaultdict(lambda: defaultdict(dict)))
    for tid, raw in db.execute(
        """SELECT i.track,i.candidates FROM batch_items i JOIN tracks t ON t.id=i.track
        WHERE i.batch IN (SELECT value FROM json_each(?)) AND t.review=0 AND i.state IN ('成功','待复核','已复核')""",
        (json.dumps(batch if isinstance(batch, list) else [batch]),),
    ):
        for row in json.loads(raw):
            if (
                not all(row.get(k) for k in ("source", "release", "album", "id"))
                or row.get("edition")
                or row.get("release") == "0"
                or any(c.endswith("不一致") for c in row.get("conflicts", []))
            ):
                continue
            for k, flag in (("year", "sharedYear"), ("albumArtist", "sharedCredit")):
                if (
                    row.get(flag)
                    or k in (row.get("cacheDerived") or ())
                    or rules.validity(k, row.get(k)) != "有效"
                ):
                    continue
                normalized = quality.normalize(k, row[k])[0]
                if normalized:
                    groups[_key(row)][k][normalized][(tid, row["id"])] = (
                        normalized if k == "year" else row[k]
                    )
    result = {}
    for key, values in groups.items():
        if any(len(variants) > 1 for variants in values.values()):
            continue
        facts = {}
        for field, variants in values.items():
            refs = next(iter(variants.values()))
            count = min(len({t for t, _ in refs}), len({song for _, song in refs}))
            if count >= 2:
                facts[field] = (next(iter(refs.values())), count)
        if facts:
            result[key] = facts
    return result


def apply(rows, index):
    """只补缺项，保留继承标志和独立曲目数。新值仍须经过录音和发行校验。"""
    if index:
        for row in rows:
            if not row.get("release") or row.get("edition"):
                continue
            facts = index.get(_key(row), {})
            if any(
                row.get(k)
                and quality.normalize(k, row[k])[0] != quality.normalize(k, v)[0]
                for k, (v, n) in facts.items()
            ):
                continue
            for k, (v, n) in facts.items():
                if not row.get(k):
                    row[k] = v
                    row["sharedYear" if k == "year" else "sharedCredit"] = True
                    row.setdefault("releasePeers", {})[k] = n
    return rows


def _lines(text):
    result = []
    for line in text.splitlines():
        line = unicodedata.normalize("NFKC", line.strip())
        if not line or re.fullmatch(r"\[(?:ti|ar|al|by|offset):[^]]*\]", line, re.I):
            continue
        m = re.fullmatch(r"\[(\d{1,3}):([0-5]\d)(?:[.:](\d{1,3}))?\]([^\[\]]+)", line)
        if not m:
            return []
        body = re.sub(r"[\s,，.。!?！？、…]+", "", m[4]).casefold()
        if not body:
            return []
        result.append(
            (
                body,
                int(m[1]) * 60000 + int(m[2]) * 1000 + int(((m[3] or "") + "000")[:3]),
            )
        )
    return result


def _same_timeline(values):
    lines = [_lines(v) for v in values]
    if not lines or len(lines[0]) < 3 or len({len(v) for v in lines}) != 1:
        return False
    for group in zip(*lines):
        stamps = [t for _, t in group]
        if len({s for s, _ in group}) != 1 or max(stamps) - min(stamps) > 300:
            return False
    for row in lines[1:]:
        delta = [a[1] - b[1] for a, b in zip(lines[0], row)]
        if max(delta) - min(delta) > 100:
            return False
    return True


def equivalent(field, values):
    """合并相同正文和时间轴，或经校验且视觉近似的同版封面。"""
    if values and all(isinstance(v, ResourceDigest) for v in values):
        # 封面以首张为基准，歌词需全部签名一致或任意两条时间轴均兼容。
        first = next(iter(values))
        if field == "coverArt":
            return all(v == first or v in first.metadata["similar"] for v in values)
        if field == "lyrics":
            return all(
                v.metadata["signature"] == first.metadata["signature"] for v in values
            ) or all(
                a == b or b in a.metadata["similar"] for a in values for b in values
            )
    if field == "lyrics":
        return len(
            {tuple(quality.lyric_signature(v)) for v in values}
        ) == 1 or _same_timeline(values)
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
