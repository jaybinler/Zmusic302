"""以资料库分区内的专辑标识聚合，仅共享明确的发行信息。"""

import base64
import json
import re
from collections import defaultdict

from . import fill_stats, evidence, providers, matching, quality, rules
from .settings import Failure
from .storage import digest

SHARED = ("album", "albumArtist", "year", "coverArt")
POSITIONS = {"discNumber", "track"}


def comparable(local, row):
    """有碟号标记时必须与候选碟号一致，比较后保留原始专辑名。"""
    orig = row.get("album", "")
    base = dict(local)
    candidate = dict(row)
    for s in (base, candidate):
        raw = s.get("album", "")
        m = re.search(r"(?i)\s*[-_（( ](?:cd|disc)\s*(\d+)[)）]?\s*$", raw)
        if (
            m
            and str(row.get("discNumber")) == str(int(m[1]))
            and (
                not local.get("discNumber")
                or str(local["discNumber"]) == str(int(m[1]))
            )
        ):
            s["album"] = raw[: m.start()].strip()
    result = matching.assess(base, candidate)
    if orig:
        result["album"] = orig
    return result


def norm(k, v):
    """仅清理比较值，不改写原标签。"""
    if k == "album":
        v = re.sub(r"(?i)\s*[-_（( ](?:cd|disc)\s*\d+[)）]?\s*$", "", v)
    return quality.normalize(k, v)[0]


def title(v, artist):
    """移除已知歌手前缀与音质描述，保留版本标记。"""
    v = re.sub(
        r"(?i)[（(【\[](高品质|无损音质|无损|HQ|SQ|320kbps)[)）】\]]\s*$", "", v
    ).strip()
    prefix, sep, rest = v.partition(" - ")
    if sep and artist and rest and norm("artist", prefix) == norm("artist", artist):
        return rest.strip()
    return v


class Book:
    """本次任务内的原始专辑目录，自动写入不能作为新一轮独立证据。"""

    @classmethod
    def for_track(cls, db, scope, snap):
        """写入前重新读取本库同一发行的候选，包含任务启动后新增的歌曲。"""
        aid = snap["detail"].get("albumId") or snap["local"].get("albumId")
        if aid and aid != "0":
            clause = "json_extract(t.summary,'$.albumId')=?"
            arg = aid
        else:
            folder = db.execute(
                "SELECT folder FROM track_dirs WHERE track=?", (snap["track"],)
            ).fetchone()
            clause = (
                "coalesce(json_extract(t.summary,'$.albumId'),'0') IN ('','0') AND "
            )
            if folder and folder[0]:
                clause += "d.folder=?"
                arg = folder[0]
            else:
                clause += "d.folder IS NULL AND json_extract(t.summary,'$.year')=?"
                arg = snap["local"].get("year")
        ids = [
            r[0]
            for r in db.execute(
                "SELECT t.id FROM tracks t LEFT JOIN track_dirs d ON d.track=t.id WHERE t.scope=? AND t.review=0 AND "
                + clause,
                (scope, arg),
            )
        ]
        return cls(db, scope, ids or [snap["track"]])

    def __init__(self, db, scope, subset=None):
        restrict = " AND t.id IN (SELECT value FROM json_each(?))" if subset else ""
        args = (scope, json.dumps(list(subset))) if subset else (scope,)
        self.stable = set()
        self.fallback = set()
        self.artists = defaultdict(set)
        self.confirmed = {}
        self.sids = {}
        self.groups = defaultdict(dict)
        self.track = {}
        self.values = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
        self.cover_labels = defaultdict(lambda: defaultdict(set))
        self.remote = {}
        self.art_info = {}
        self.identities = {}
        for tid, raw, original, detail, art, folder, sid in db.execute(
            """SELECT t.id,t.summary,r.value,d.value,coalesce(a.preview,c.preview),p.folder,t.sid
        FROM tracks t JOIN observations d ON d.track=t.id AND d.verified=1 AND d.source='getSong'
        LEFT JOIN track_dirs p ON p.track=t.id
        LEFT JOIN observations r ON r.track=t.id AND r.verified=1 AND r.source='原曲'
        LEFT JOIN assets a ON a.track=t.id AND r.track IS NOT NULL
        LEFT JOIN covers c ON c.track=t.id
        WHERE t.scope=? AND t.review=0"""
            + restrict,
            args,
        ):
            song = json.loads(raw or "{}")
            base = json.loads(original or "{}")
            detail = json.loads(detail)
            aid = detail.get("albumId") or song.get("albumId")
            self.sids[tid] = sid
            if not aid or aid == "0":
                artist = song.get("albumArtist") or song.get("artist")
                if (
                    not song.get("album")
                    or not artist
                    or base.get("albumId") not in (None, "", "0")
                ):
                    continue
                year = song.get("year", "")
                anchor = folder or (
                    year if rules.validity("year", year) == "有效" else ""
                )
                group = digest(
                    scope,
                    "search",
                    norm("album", song["album"]),
                    norm("artist", artist),
                    anchor,
                )
                if anchor and norm("album", song["album"]) and norm("artist", artist):
                    self.fallback.add(group)
            else:
                if base.get("albumId") not in (None, "", "0", aid):
                    continue
                group = digest(scope, aid)
                self.stable.add(group)
            self.identities[tid] = (
                norm("title", song.get("title", "")),
                norm("artist", song.get("artist", "")),
            )
            if self.identities[tid][1]:
                self.artists[group].add(self.identities[tid][1])
            self.groups[group][tid] = song
            self.track[tid] = group
            for k in SHARED:
                seen = set()
                for data in (base, detail):
                    v = art if k == "coverArt" else data.get(k)
                    if not v or v in seen:
                        continue
                    seen.add(v)
                    self._add(
                        group, tid, k, v, False, detail.get(k) if data is base else None
                    )
        for tid, k, v, event, decision in db.execute(
            """SELECT e.track,e.field,coalesce(e.value,r.content),e.id,e.decision FROM online_current c
        JOIN online_events e ON e.id=c.event JOIN tracks t ON t.id=c.track LEFT JOIN online_resources r ON r.hash=e.resource
        WHERE t.scope=? AND t.review=0 AND (e.decision IN ('确认','编辑','专辑确认') OR e.field='coverArt') AND e.field IN ('album','albumArtist','year','coverArt')"""
            + restrict,
            args,
        ):
            if tid in self.track and k in SHARED and v:
                confirmed = decision in ("确认", "编辑", "专辑确认")
                if k == "coverArt" and confirmed:
                    self.confirmed[tid] = event
                self._add(self.track[tid], tid, k, v, confirmed if confirmed else None)

    def _add(self, group, tid, k, v, confirmed, detail_value=None):
        if k == "year" and rules.validity(k, v) != "有效":
            return
        if k == "coverArt":
            if (
                not isinstance(v, str)
                or len(v) > 2000000
                or not re.match(r"^data:image/(?:jpeg|png|webp|gif);base64,", v)
            ):
                return
            image_id = digest(v)
            if image_id not in self.art_info:
                try:
                    info = providers._image(
                        base64.b64decode(v.partition(",")[2], validate=True)
                    )
                except (Failure, ValueError, OSError):
                    return
                if info.get("coverError"):
                    return
                self.art_info[image_id] = {
                    k: info[k] for k in ("coverPixels", "coverArea")
                }
        key = digest(v) if k == "coverArt" else norm(k, v)
        if key:
            if k in ("album", "albumArtist"):
                # 只在封面比对中合并同曲 getSong 逐字佐证的乱码。保留原值及其他字段的冲突判断。
                label = key
                if detail_value and detail_value != v:
                    candidate, confidence, _ = rules.inspect_field(k, v, detail_value)
                    if confidence == "高" and candidate == detail_value:
                        label = norm(k, detail_value)
                self.cover_labels[group][k].add(label)
            entries = self.values[group][k][key]
            entries.append((tid, entries[0][1] if entries else v, confirmed))

    def select(self, snap, targets, *, strict=False):
        """严格模式和无稳定 ID 的发行仅复用封面，须人工确认或两首独立原曲互证。"""
        tid = snap["track"]
        group = self.track.get(tid)
        if group not in self.stable and group not in self.fallback:
            return {}
        local = snap["local"]
        vals = self.values[group]
        cover_only = strict or group not in self.stable
        for k in ("album", "year", "albumArtist"):
            labels = vals[k] if k == "year" else self.cover_labels[group][k]
            if (
                len(labels) > 1
                or local.get(k)
                and labels
                and norm(k, local[k]) not in labels
            ):
                return {}
            if len(vals[k]) > 1:
                cover_only = True
        if len(self.cover_labels[group]["album"]) != 1:
            return {}
        out = {}
        for k in SHARED:
            if cover_only and k != "coverArt":
                continue
            if k == "album" and len({r[1] for v in vals[k].values() for r in v}) > 1:
                continue
            if (
                k not in targets
                or not vals[k]
                or (k != "coverArt" and len(vals[k]) != 1)
                or k not in local["missing"]
                or local.get(k)
                or k in local["manual"]
            ):
                continue
            variants = vals[k]
            if (
                k == "coverArt"
                and not vals["albumArtist"]
                and len(self.artists[group]) != 1
            ):
                continue
            if k == "coverArt" and len(variants) > 1:
                if not evidence.equivalent(
                    k, {key: [self.art_info[key]] for key in variants}
                ):
                    continue
            refs = [
                r
                for group_refs in variants.values()
                for r in group_refs
                if r[0] != tid and r[2] is not None
            ]
            if k == "coverArt":
                refs.sort(
                    key=lambda r: (r[2], self.art_info[digest(r[1])]["coverArea"]),
                    reverse=True,
                )

            independent = {
                self.identities[t] for t, _, _ in refs if self.identities[t][0]
            } - {self.identities[tid]}
            confirmed = any(r[2] for r in refs)
            if len(independent) < 2 and not confirmed:
                continue
            out[k] = {
                "id": group,
                "source": "library",
                "blocked": {},
                k: refs[0][1],
                "peerCount": len(independent),
                "peerBasis": "人工确认" if confirmed else "同专原始资料",
            }
            if k == "coverArt" and confirmed:
                out[k]["coverParent"] = self.confirmed[refs[0][0]]
        return out

    async def lookup(self, online, cmd, snap, prefs, gaps):
        """按专辑查询，最多核实每来源两个发行版本，缓存仅对本任务生效。"""
        tid = snap["track"]
        key = self.track.get(tid)
        if (
            not key
            or not set(gaps).intersection((*SHARED, *POSITIONS))
            or len(self.groups[key]) < 2
        ):
            return [], {}
        local = snap["local"]
        album = local.get("album", "")
        if (
            not album
            or not local.get("artist")
            or len(album) > 128
            or re.search(
                r"(?i)[\\:/?=&\x00-\x1f]|token|cookie|password|authorization", album
            )
        ):
            return [], {}
        if key in self.remote:
            for src in ("qq", "netease"):
                if src in prefs:
                    fill_stats.count(src, "hits")
            matches, errors = self.remote[key]
            return matches.get(tid, []), dict(errors)
        matches = defaultdict(list)
        errors = {}
        for src in ("netease", "qq"):
            if src not in prefs:
                continue
            try:
                results = await online._read(cmd, src, {"albumSearch": album})
                exact = {
                    r["id"]
                    for r in results
                    if norm("album", r["title"]) == norm("album", album)
                }
                if len(exact) > 2:
                    continue
                for release in sorted(exact):
                    items = await online._read(
                        cmd,
                        src,
                        {"albumLookup": release, "positions": True, "art": True},
                    )
                    if not items or items[0]["id"] != release:
                        continue
                    rated = compare(self.groups[key], items)
                    for t, r in rated.items():
                        matches[t].append(r)
            except Failure as exc:
                if exc.code == "source_disabled":
                    raise
                errors[src] = exc.code
        if len(self.remote) >= 6:
            self.remote.pop(next(iter(self.remote)))
        if not errors:
            self.remote[key] = matches, errors
        return matches.get(tid, []), dict(errors)


def compare(songs, items, *, legacy=False, diagnostics=None):
    """以曲名唯一映射、艺人、时长、曲序及发行证据计算可审计的整专辑分数。"""
    notes = diagnostics if diagnostics is not None else {}
    notes["status"] = "专辑证据不足"
    notes["exceptions"] = {}
    header = items[0]
    rows = items[1:]
    if len(rows) < 2 or len(songs) < 2:
        return {}
    index = defaultdict(list)
    for r in rows:
        index[norm("title", title(r["title"], r.get("artist", "")))].append(r)
    hits = {}
    seen = set()
    year = order = False
    for tid, s in songs.items():
        if not s.get("album") or norm("album", s["album"]) != norm(
            "album", header["title"]
        ):
            notes["status"] = "专辑名称不一致"
            return {}
        if s.get("year") and header.get("year"):
            if norm("year", s["year"]) != norm("year", header["year"]):
                notes["status"] = "发行年份不一致"
                return {}
            year = True
        if (
            s.get("albumArtist")
            and header.get("albumArtist")
            and norm("albumArtist", s["albumArtist"])
            != norm("albumArtist", header["albumArtist"])
        ):
            notes["status"] = "专辑艺术家不一致"
            return {}
        name = title(s.get("title", ""), s.get("artist", ""))
        choices = index[norm("title", name)]
        if len(choices) != 1:
            notes["exceptions"][str(tid)] = "曲名歧义" if choices else "曲名未命中"
            continue
        r = choices[0]
        if r["id"] in seen:
            notes["status"] = "曲目重复映射"
            return {}
        row = {k: v for k, v in header.items() if k not in ("title", "id")}
        row.update(
            r, release=header["id"], album=header["title"], source=header["source"]
        )
        scored = comparable(
            dict(s, title=name),
            dict(row, title=title(row["title"], row.get("artist", ""))),
        )
        conflicts = [c for c in scored["conflicts"] if c.endswith("不一致")]
        if conflicts:
            notes["exceptions"][str(tid)] = "、".join(conflicts)
            if legacy:
                return {}
            continue
        if not all(scored["points"][k] for k in ("曲名", "歌手", "时长", "版本")):
            notes["exceptions"][str(tid)] = "版本歧义或缺少元数据"
            continue
        if row.get("edition"):
            notes["status"] = "发行版本歧义"
            return {}
        if s.get("track") and row.get("track"):
            order = True
            if not legacy:
                row["orderAligned"] = True
        seen.add(row["id"])
        hits[tid] = row
    score = round(35 * len(hits) / len(songs)) + 20 + 20 + 15 + 5 * year + 5 * order
    notes.update(score=score, matched=len(hits), status="覆盖或评分不足")
    # 缺少年份及曲序时仅为单首时长异常保留高覆盖映射，其他组沿用原门槛。
    isolated = (
        not legacy
        and len(hits) == len(songs) - 1
        and len(hits) / len(songs) >= 0.9
        and list(notes["exceptions"].values()) == ["时长不一致"]
    )
    if len(hits) < 2 or (score < 90 and not isolated) or len(hits) / len(songs) < 0.8:
        return {}
    notes["status"] = "命中"
    for row in hits.values():
        row["albumScore"] = score
    return hits
