"""识别标签的白名单和规范化，忽略无效值与相互冲突的标识。"""

import re

from .settings import Failure

ALIASES = {
    "recording": (
        "recording",
        "musicbrainztrackid",
        "musicbrainzrecordingid",
        "mbid",
        "ufidhttpmusicbrainzorg",
    ),
    "releaseId": ("releaseid", "musicbrainzalbumid", "musicbrainzreleaseid"),
    "acoustid": ("acoustid", "acoustidid"),
    "isrc": ("isrc", "tsrc"),
}


def extract(tags):
    """兼容 ID3 UFID/TXXX、Vorbis 和 MP4 自由标签；不接受指纹正文。"""
    found = {}
    for name, values in tags.items():
        key = (
            re.sub("[^a-z0-9]", "", name.lower())
            .removeprefix("txxx")
            .removeprefix("comappleitunes")
        )
        field = next((k for k, names in ALIASES.items() if key in names), None)
        if not field:
            continue
        values = getattr(values, "text", getattr(values, "data", values))
        for v in values if isinstance(values, (list, tuple)) else [values]:
            if isinstance(v, bytes):
                if not v.isascii():
                    continue
                v = v.decode("ascii")
            val = str(v).strip().lower()
            if field == "isrc":
                val = val.upper().replace("-", "")
                if not re.fullmatch("[A-Z]{2}[A-Z0-9]{3}[0-9]{7}", val):
                    continue
            elif not re.fullmatch(
                "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", val
            ) or not val.strip("0-"):
                continue
            found.setdefault(field, set()).add(val)
    return {k: next(iter(v)) for k, v in found.items() if len(v) == 1}


def expression(ids):
    """只允许从校验后的标识组装 MusicBrainz 查询。"""
    valid = extract(ids)
    terms = [
        f"{name}:{valid[k]}"
        for k, name in (("recording", "rid"), ("releaseId", "reid"), ("isrc", "isrc"))
        if k in valid
    ]
    if not terms:
        raise Failure(400, "invalid_input")
    return " AND ".join(terms)
