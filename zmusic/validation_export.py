"""可离线复算的验证证据。原始媒体、凭据和外部地址不能进入文件。"""

import json
import os
import re
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from itertools import combinations

from . import __version__, evidence, matching, quality, recognition, rescore
from .settings import Failure
from .storage import digest

SCHEMA = "1.0"
ALGORITHM = "0.4.34.1"


def environment():
    commit = os.getenv("ZMUSIC_BUILD_COMMIT", "")
    return dict(
        appVersion=__version__,
        algorithmVersion=ALGORITHM,
        buildCommit=commit if re.fullmatch("[a-fA-F0-9]{7,64}", commit) else None,
    )


def _resources(rows, local):
    """保存决定资源可用性、去重和近似比较的事实，不保存歌词、像素或音频。"""
    for field in ("lyrics", "coverArt"):
        candidates = [r for r in rows if r.get(field)]
        refs = []
        for row in candidates:
            text = row[field]
            meta = dict(digest=digest(text), similar=[])
            if field == "lyrics":
                synced = bool(matching.STAMP.search(text))
                meta.update(
                    synced=synced,
                    signature=quality.lyric_signature(text),
                    timeline=matching._timeline(local, dict(row, synced=synced)),
                    duplicate=matching.duplicate_lyrics(local, text),
                )
            refs.append((row, meta))
        for (row, left), (other, right) in combinations(refs, 2):
            a, b = row[field], other[field]
            if a == b:
                continue
            same = (
                evidence._same_timeline([a, b])
                if field == "lyrics"
                else evidence.equivalent(field, {a: [row], b: [other]})
            )
            if same:
                left["similar"].append(right["digest"])
                right["similar"].append(left["digest"])
        for row, meta in refs:
            row[field] = meta


def _media_rows(entry):
    sample, result = entry["sample"], entry["result"]
    return [
        sample["local"],
        *sample["old"],
        *sample["reuse"].values(),
        *result.get("byId", []),
        *result.get("byPrint", []),
    ]


_SECRET = re.compile(
    r"(?i)url|cookie|token|path|password|secret|fingerprint|authorization|api[_-]?key|"
    r"app[_-]?key|user[_-]?key|directlink|pickcode|coverpixels|^audio|^image$|"
    r"^(?:sid|identity|account|user|username|credentials|headers|raw|base64|file|filename|lrc|lyricText|coverData)$"
)
_PRIVATE = re.compile(
    r"(?i)://|(?:^|\s)(?:[a-z]:[\\/]|/[^/\s]+/|\\\\)|^/|data:(?:image|audio)/|"
    r"(?:cookie|token|password|authorization|api_key|pickcode)\s*[:=]"
)


def safe_export(value):
    if isinstance(value, dict):
        return {
            k: safe_export(v)
            for k, v in value.items()
            if not _SECRET.search(k)
            and not _PRIVATE.search(k)
            # 旧候选可能夹带额外的嵌套媒体，只允许摘要和结构化证据。
            and not (
                k in rescore.RESOURCE
                and isinstance(v, str)
                and v
                and not re.fullmatch("[a-f0-9]{12}", v)
            )
        }
    if isinstance(value, (list, tuple)):
        return [safe_export(v) for v in value]
    if isinstance(value, str) and _PRIVATE.search(value):
        return ""
    return value


def portable(bundle):
    """只处理刚从数据库反序列化的独立副本。"""
    identities = {}
    for entry in bundle["samples"]:
        sample, result = entry["sample"], entry["result"]
        _resources(_media_rows(entry), sample["local"])
        sample["mediaSchema"] = 1
        # 目录推断只需要包内身份相等关系。
        identity = sample.pop("identity", None)
        sample["fileGroup"] = identities.setdefault(identity, len(identities) + 1)
        if proof := result.get("resourceProof"):
            proof["values"] = {
                k: v
                for k, v in proof.get("values", {}).items()
                if k in rescore.RESOURCE and re.fullmatch("[a-f0-9]{12}", v)
            }
    for group in bundle["albums"].values():
        # 专辑曲序核对只使用元数据，不能携带扫描时的媒体正文。
        for song in group["songs"].values():
            for field in rescore.RESOURCE:
                song.pop(field, None)
        for songs in group["record"].get("items", []):
            for song in songs:
                for field in rescore.RESOURCE:
                    song.pop(field, None)
    return safe_export(bundle)


def restore(samples):
    """恢复仅供回放的资源引用，避免把摘要作为新歌词或再次散列。"""
    if not any(e["sample"].get("mediaSchema") for e in samples):
        return samples
    samples = deepcopy(samples)
    for entry in samples:
        if entry["sample"].pop("mediaSchema", None) != 1:
            raise ValueError("mediaSchema")
        entry["sample"]["identity"] = entry["sample"].pop("fileGroup")
        for row in _media_rows(entry):
            for field in rescore.RESOURCE:
                if row.get(field):
                    metadata = row[field]
                    if not re.fullmatch("[0-9a-f]{64}", metadata["digest"]):
                        raise ValueError("digest")
                    row[field] = evidence.ResourceDigest(metadata)
    return samples


def _summary(items):
    fields = {}
    coverage = Counter()
    for item in items:
        values = item["stages"][-1]["values"]
        targets = item["targets"]
        hits = 0
        for k in targets:
            counts = fields.setdefault(k, dict(missing=0, covered=0))
            counts["missing"] += 1
            if k in values:
                counts["covered"] += 1
                hits += 1
        coverage[
            "none" if not hits else "full" if hits == len(targets) else "partial"
        ] += 1
    return dict(
        totalFields=sum(f["missing"] for f in fields.values()),
        reliableCandidates=sum(f["covered"] for f in fields.values()),
        fullyCovered=coverage["full"],
        partiallyCovered=coverage["partial"],
        uncovered=coverage["none"],
        actualWrites=0,
        fields=fields,
    )


def _regressions(items):
    for item in items:
        diag = item["diagnostic"]
        before = diag["v418"]
        after = item["stages"][-1]["values"]
        lost = sorted(before.keys() - after.keys())
        changed = sorted(
            k for k in before.keys() & after.keys() if before[k] != after[k]
        )
        if item["verdict"] == "错误" or lost or changed:
            yield dict(
                track=item["track"], verdict=item["verdict"], lost=lost, changed=changed
            )


def analysis(row, bundle, checks, replay):
    """从同一组导出证据生成基线。回放只读取证据和独立的人工判断。"""
    original = replay(**bundle, checks=checks)
    data = portable(bundle)
    result = replay(**data, checks=checks)
    # 不把脱敏造成的决策变化误报为导出时的真实基线。
    if original["report"] != result["report"] or any(
        a["stages"] != b["stages"]
        for a, b in zip(original["items"], result["items"], strict=True)
    ):
        raise Failure(409, "validation_export_mismatch")
    report, items = result["report"], result["items"]
    opts = json.loads(row["options"])
    frozen = safe_export(opts.get("frozen", {}))
    options = {
        k: opts[k]
        for k in ("selected", "sources", "useAc", "albums", "ids", "seconds", "mib")
        if k in opts
    }
    options = safe_export(options)
    if "fingerprint" in opts:
        options["useFingerprint"] = bool(opts["fingerprint"])
    return dict(
        schemaVersion=SCHEMA,
        environment=dict(
            **environment(), exportedAt=datetime.now(timezone.utc).isoformat()
        ),
        task=dict(
            id=row["id"],
            batchId=row["batch"],
            state=row["state"],
            createdAt=row["stamp"],
            sampleCount=len(items),
            options=options,
        ),
        sampling=dict(
            requested=frozen.get("count"),
            frozenWith=frozen.get("environment"),
            method=frozen.get("method"),
            strata=report["strata"],
        ),
        configuration=dict(
            mode="smart",
            minSimilarity=recognition.MIN_SIMILARITY,
            durationToleranceSeconds=matching.DURATION_TOLERANCE,
            stages=["baseline", "album", "identifiers", "fingerprintAndConsensus"],
            regressionBaseline="0.4.18",
        ),
        summary=_summary(items),
        report=report,
        **data,
        results=items,
        manualReviews=[dict(track=i["track"], verdict=i["verdict"]) for i in items],
        regressionCases=list(_regressions(items)),
    )


def offline(data, replay):
    """旧包没有人工核对记录。新包绝不将导出时的算法结果作为输入。"""
    samples, albums = data["samples"], data["albums"]
    if not isinstance(samples, list) or not samples or not isinstance(albums, dict):
        raise ValueError("samples")
    if "schemaVersion" not in data:
        if set(data) != {"samples", "albums"}:
            raise ValueError("schemaVersion")
        return replay(samples, albums)
    if data["schemaVersion"] != SCHEMA or any(
        e["sample"].get("mediaSchema") != 1 for e in samples
    ):
        raise ValueError("schemaVersion")
    tracks = {e["sample"]["track"] for e in samples}
    if not all(type(t) is int and t > 0 for t in tracks):
        raise ValueError("track")
    reviews = data["manualReviews"]
    checks = {r["track"]: r["verdict"] for r in reviews}
    if (
        len(tracks) != len(samples)
        or data["task"]["sampleCount"] != len(tracks)
        or len(reviews) != len(tracks)
        or tracks != checks.keys()
        or any(v not in ("正确", "错误", "未核对") for v in checks.values())
    ):
        raise ValueError("manualReviews")
    return replay(samples, albums, checks)


def comparison(data, current):
    """输出变化字段名和样本序号，不打印曲名、标签或候选原文。"""
    baseline = {r["track"]: r for r in data["results"]}
    if len(baseline) != len(data["results"]) or baseline.keys() != {
        r["track"] for r in current["items"]
    }:
        raise ValueError("results")
    totals = Counter(added=0, lost=0, changed=0)
    changes = []
    for n, item in enumerate(current["items"], 1):
        old = baseline[item["track"]]
        a, b = old["stages"][-1]["values"], item["stages"][-1]["values"]
        diff = dict(
            added=sorted(b.keys() - a.keys()),
            lost=sorted(a.keys() - b.keys()),
            changed=sorted(k for k in a.keys() & b.keys() if a[k] != b[k]),
        )
        totals.update({k: len(v) for k, v in diff.items()})
        if old != item:
            changes.append(
                dict(
                    sample=n,
                    verdict=item["verdict"],
                    sections=sorted(
                        k for k in old.keys() | item.keys() if old.get(k) != item.get(k)
                    ),
                    **diff,
                )
            )
    return dict(
        baselineAlgorithm=data["environment"]["algorithmVersion"],
        currentAlgorithm=current["report"]["algorithm"],
        identical=not changes
        and data["report"] == current["report"]
        and data["summary"] == _summary(current["items"]),
        baselineCoverage=data["summary"]["reliableCandidates"],
        currentCoverage=_summary(current["items"])["reliableCandidates"],
        fields=totals,
        samples=changes,
    )
