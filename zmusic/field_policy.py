"""统一补全字段分级、检索范围及当前资料完整度。"""

import json
import re
import unicodedata
from collections import Counter

from . import rules

LEVELS = {
    "title": "核心",
    "artist": "核心",
    "album": "核心",
    "coverArt": "高",
    "lyrics": "高",
    "year": "中",
    "albumArtist": "中",
    "track": "中",
    "discNumber": "可选",
}
CORE = frozenset(k for k, v in LEVELS.items() if v in ("核心", "高"))
DISC = "discNumber"
_MARK = re.compile(
    r"(?i)(?<![a-z0-9])(?:cd|disc|disk)[ _-]*0*([1-9]\d?)(?![a-z0-9])|第\s*0*([1-9]\d?)\s*[碟盘]"
)


def marker(text):
    """只提取明确的碟号提示，不保存原路径或推断默认值。"""
    values = {a or b for a, b in _MARK.findall(str(text))}
    return next(iter(values)) if len(values) == 1 else "冲突" if values else ""


def multi_albums(db, scope):
    """按资料库内稳定专辑 ID 识别多碟信号，不以同名专辑或重复歌曲推断具体碟号。"""
    albums = set()
    for aid, disc in db.execute(
        """SELECT json_extract(t.summary,'$.albumId'),
      coalesce(e.value,json_extract(t.summary,'$.discNumber')) FROM tracks t
      LEFT JOIN online_current c ON c.track=t.id AND c.field='discNumber'
      LEFT JOIN online_events e ON e.id=c.event
      WHERE t.scope=? AND t.review=0 AND json_extract(t.summary,'$.albumId') IS NOT NULL""",
        (scope,),
    ):
        if (
            aid
            and aid != "0"
            and rules.validity(DISC, disc) == "有效"
            and int(unicodedata.normalize("NFKC", str(disc)).split("/")[-1]) > 1
        ):
            albums.add(aid)
    return sorted(albums)


def passive(local, opt):
    """返回只允许随其他目标采纳的字段。单独手选碟号可主动检索。"""
    if (
        opt.get("discRequest")
        or local.get("discHint")
        or local.get("multi")
        or local.get("albumId") in opt.get("multiAlbums", ())
    ):
        return set()
    return {DISC}


def unresolved(local, opt, reasons):
    """可选缺项不派发任务，保留真实候选分歧。"""
    return {
        k: v
        for k, v in reasons.items()
        if k not in passive(local, opt) or v in ("候选值不一致", "发行版本有分歧")
    }


def completeness(db, scope, batch=None):
    """以已索引歌曲的字段格为分母。缺失、未核验和无效数值不计为完整。"""
    rows = db.execute(
        """SELECT i.summary,i.gaps,i.unknowns FROM song_index i JOIN tracks t ON t.id=i.track
    WHERE t.scope=? AND t.review=0 AND (? IS NULL OR t.id IN (SELECT track FROM batch_items WHERE batch=?))""",
        (scope, batch, batch),
    )
    counts = Counter()
    songs = only = full = core = 0
    states = Counter()
    combos = Counter()
    singles = Counter()
    for raw, gaps, unknowns in rows:
        songs += 1
        song = json.loads(raw)
        missing = set(json.loads(gaps))
        unknown = set(json.loads(unknowns))
        valid = set()
        for k in LEVELS:
            if k in missing:
                states["缺失"] += 1
            elif k in unknown:
                states["未核验"] += 1
            elif (
                k not in ("lyrics", "coverArt")
                and rules.validity(k, song.get(k)) != "有效"
            ):
                states["无效" if song.get(k) else "缺失"] += 1
            else:
                valid.add(k)
        counts.update(valid)
        core += CORE <= valid
        full += len(valid) == len(LEVELS)
        gaps = LEVELS.keys() - valid
        only += gaps == {DISC}
        if batch is not None and gaps:
            combos["+".join(sorted(gaps))] += 1
            if len(gaps) == 1:
                singles.update(gaps)

    def rate(keys):
        return (
            round(100 * sum(counts[k] for k in keys) / (songs * len(keys)), 2)
            if songs
            else None
        )

    return dict(
        songs=songs,
        core=rate(CORE),
        all=rate(LEVELS),
        coreComplete=core,
        complete=full,
        onlyDisc=only,
        combinations=combos,
        single=singles,
        optionalMissing=songs - counts[DISC],
        states=states,
        fields={k: rate([k]) for k in LEVELS},
        levels=LEVELS,
    )
