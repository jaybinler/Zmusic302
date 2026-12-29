"""版本化封面解析。只缓存通过身份检查后的不可变图片变体。"""

import base64
import io
import re
from functools import lru_cache
from threading import BoundedSemaphore

from fastapi.responses import Response
from PIL import Image

from . import overlay_store as store
from .settings import Failure
from .storage import digest

PREFIX = "zm1-"
_decoders = BoundedSemaphore(2)
ID = re.compile(r"zm1-([0-9a-f]{1,16})-([0-9a-f]{32})")


def resolve(db, scope, opts, key, historical=False):
    """旧引用仅用于核实所属曲目，读取本地图片必须匹配当前版本。"""
    m = ID.fullmatch(key)
    if not m or not opts["coverArt"]:
        return None
    tid = int(m[1], 16)
    if tid > 2**63 - 1:
        return None
    row = db.execute(
        "SELECT sid FROM tracks WHERE scope=? AND id=? AND review=0", (scope, tid)
    ).fetchone()
    if row:
        t = store.tracks(db, scope, [row[0]]).get(row[0])
        if t and t.values.get("coverArt") and t.art_id(scope) == key:
            return t
        if t and historical:
            for (ref,) in db.execute(
                """SELECT resource FROM online_events WHERE track=? AND field='coverArt'
                AND resource IS NOT NULL ORDER BY id DESC LIMIT 64""",
                (tid,),
            ):
                if digest(scope, t.sid, t.identity, ref)[:32] == m[2]:
                    return t
    return None


def fetch(db, scope, opts, key):
    """鉴权后再次检查封面版本，禁止命中已失效缓存。"""
    t = resolve(db, scope, opts, key)
    return store.resource(db, t, "coverArt") if t else None


@lru_cache(maxsize=16)
def _render(data, size):
    if (
        len(data) > 2000000
        or not data.startswith("data:image/")
        or ";base64," not in data
    ):
        raise ValueError("invalid_cover")
    raw = base64.b64decode(data.partition(";base64,")[2], validate=True)
    with Image.open(io.BytesIO(raw), formats=["PNG", "JPEG", "WEBP", "GIF"]) as im:
        if im.width * im.height > 16000000:
            raise ValueError("invalid_cover")
        im.load()
        if not size or max(im.size) <= size:
            return raw, Image.MIME[im.format]
        im.thumbnail((size, size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.convert("RGB").save(buf, format="JPEG", quality=90)
        return buf.getvalue(), "image/jpeg"


def image(data, size):
    """限制解码像素及输出边长，保持宽高比。"""
    if size and not re.fullmatch(r"\d{1,5}", size):
        raise Failure(400, "invalid_input")
    with _decoders:
        raw, mime = _render(data, min(2048, int(size or 0)))
    return Response(raw, media_type=mime)
