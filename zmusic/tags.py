"""仅向已校验的 CDN 请求标签需要的区间，解析工作在线程中运行。"""

import base64
import io
import time

import httpx
from mutagen.flac import FLAC
from mutagen.id3 import ID3, ID3NoHeaderError
from mutagen.mp3 import BitrateMode, HeaderNotFoundError, MPEGInfo
from mutagen.mp4 import MP4

from .gateway import _image_type
from .settings import Failure

LIMIT = 8 * 1024**2
BLOCK = 65536
UA = "ZMusic302-Library"


class Ranges(io.RawIOBase):
    """为标签解析器提供有界的只读随机访问，按块缓存，拒绝整曲。"""

    def __init__(self, client, url, size, meter, deadline):
        self.client, self.url, self.length, self.meter, self.deadline = (
            client,
            url,
            size,
            meter,
            deadline,
        )
        self.pos = 0
        self.blocks = {}
        self.name = "sample"

    def tell(self):
        return self.pos

    def seek(self, offset, whence=0):
        target = (0, self.pos, self.length)[whence] + offset
        if target < 0:
            raise OSError("invalid seek")
        self.pos = target
        return target

    def _block(self, start):
        if start in self.blocks:
            return self.blocks[start]
        count = min(BLOCK, self.length - start)
        if self.meter[0] + count >= self.length or self.meter[0] + count > LIMIT:
            raise Failure(422, "range_limit")
        end = start + count - 1
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        if self.client is None:
            self.url.seek(start)
            block = self.url.read(count)
            self.meter[0] += len(block)
            if len(block) != count:
                raise Failure(422, "short_range")
            self.blocks[start] = block
            return block
        with self.client.stream(
            "GET",
            self.url,
            headers={
                "Range": f"bytes={start}-{end}",
                "Accept-Encoding": "identity",
                "User-Agent": UA,
            },
            timeout=min(left, 5),
        ) as response:
            h = response.headers
            if (
                response.status_code != 206
                or h.get("content-range") != f"bytes {start}-{end}/{self.length}"
                or h.get("content-encoding", "identity") != "identity"
                or h.get("content-length", str(count)) != str(count)
            ):
                raise Failure(422, "invalid_range")
            block = bytearray()
            for chunk in response.iter_raw(16384):
                self.meter[0] += len(chunk)
                if time.monotonic() > self.deadline:
                    raise TimeoutError
                if len(block) + len(chunk) > count:
                    raise Failure(422, "invalid_range")
                block.extend(chunk)
            if len(block) != count:
                raise Failure(422, "short_range")
            self.blocks[start] = bytes(block)
            return self.blocks[start]

    def read(self, size=-1):
        if time.monotonic() > self.deadline:
            raise TimeoutError
        remaining = self.length - self.pos
        n = remaining if size < 0 else min(size, remaining)
        if n > LIMIT:
            raise Failure(422, "range_limit")
        out = bytearray()
        while n > 0:
            offset = self.pos % BLOCK
            piece = self._block(self.pos - offset)[offset : offset + n]
            if not piece:
                raise Failure(422, "short_range")
            out.extend(piece)
            self.pos += len(piece)
            n -= len(piece)
        return bytes(out)


def _sources(stream, names, keys):
    """只读取受限流中的标签区，保留格式和长度，不保存标签字节。"""
    stream.seek(0)
    try:
        v2 = ID3(stream, load_v1=False)
    except ID3NoHeaderError:
        v2 = {}
    stream.seek(0, 2)
    if stream.tell() >= 128:
        stream.seek(-128, 2)
        tail = stream.read(128)
    else:
        tail = b""
    v1 = tail.startswith(b"TAG")
    result = {
        "格式": (
            "ID3v2." + str(v2.version[1]) if hasattr(v2, "version") else "未检出 ID3v2"
        )
        + (" · ID3v1" if v1 else " · 未检出 ID3v1")
    }
    for key, name in zip(keys, names):
        frame = v2.get(name)
        notes = []
        if frame is not None:
            enc = getattr(frame, "encoding", None)
            notes.append(
                f"ID3v2 {name} · {getattr(enc, 'name', enc)} · {len(str(frame))} 字符"
            )
        if v1 and key in ("title", "artist", "album", "year", "track"):
            part = {
                "title": tail[3:33],
                "artist": tail[33:63],
                "album": tail[63:93],
                "year": tail[93:97],
                "track": tail[126:127] if tail[125] == 0 else b"",
            }[key]
            body = part.rstrip(b"\x00 ")
            if body:
                notes.append(f"ID3v1 · {len(body)}/{len(part)} 字节 · 无编码声明")
        if notes:
            result[key] = "优先 " + "；另有 ".join(notes)
    return result


def parse(stream, ext, inspect_id3=False):
    """只返回可比较的标签和限长预览，不将二进制放进曲目列表。"""
    keys = (
        "title",
        "artist",
        "album",
        "albumArtist",
        "discNumber",
        "track",
        "year",
        "lyrics",
    )
    images = []
    timed_lyrics = ""
    if ext == "mp3":
        try:
            tags = ID3(stream)
        except ID3NoHeaderError:
            tags = {}
        names = ["TIT2", "TPE1", "TALB", "TPE2", "TPOS", "TRCK", "TDRC", "USLT"]
        images = [v.data for k, v in tags.items() if k.startswith("APIC")]
        synchronized = next(
            (v for k, v in tags.items() if k.startswith("SYLT") and v.format == 2), None
        )
        if synchronized:
            timed_lyrics = "\n".join(
                f"[{ms // 60000:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}]{text}"
                for text, ms in synchronized.text
            )[:32000]
        tags = {
            k.split(":")[0]: [str(v)]
            for k, v in tags.items()
            if not k.startswith("APIC")
        }
    elif ext == "flac":
        audio = FLAC(stream)
        tags = audio.tags or {}
        names = [
            "title",
            "artist",
            "album",
            "albumartist",
            "discnumber",
            "tracknumber",
            "date",
            "lyrics",
        ]
        if audio.pictures:
            images = [v.data for v in audio.pictures]
    elif ext == "m4a":
        audio = MP4(stream)
        tags = audio.tags or {}
        names = ["©nam", "©ART", "©alb", "aART", "disk", "trkn", "©day", "©lyr"]
        images = tags.get("covr") or []
    else:
        raise Failure(422, "unsupported_format")
    result = {}
    for key, name in zip(keys, names):
        values = tags.get(name)
        if values:
            value = values[0]
            if isinstance(value, tuple):
                value = value[0]
            result[key] = str(value).strip()[: 32000 if key == "lyrics" else 512]
    if ext == "mp3":
        # 只在已缓存的首段中尝试估算时长，避免额外读取音频帧。
        stream.seek(0)
        header = stream.read(BLOCK)
        try:
            info = MPEGInfo(io.BytesIO(header))
            if not info.sketchy and info.bitrate:
                if info.bitrate_mode == BitrateMode.UNKNOWN:
                    length = (stream.length - info.frame_offset) * 8 / info.bitrate
                else:
                    length = info.length
                result["duration"] = str(round(length))
        except HeaderNotFoundError:
            if not tags and not header.startswith(b"ID3"):
                raise Failure(422, "invalid_audio") from None
    elif audio.info.length:
        result["duration"] = str(round(audio.info.length))
    if inspect_id3 and ext == "mp3":
        result["_evidence"] = _sources(stream, names, keys)
    if timed_lyrics:
        result["lyrics"] = timed_lyrics
    if images:
        result["coverArt"] = "有"
        from .companions import image_ok

        image = next((v for v in images[:8] if image_ok(v)), None)
        result["imageCount"] = len(images)
        result["imageStatus"] = (
            "可用" if image else "无效图片" if len(images) <= 8 else "未完全验证"
        )
        if not image:
            return result
        mime = _image_type(image)
        if (
            result["imageStatus"] == "可用"
            and mime != "unknown"
            and len(image) <= 2 * 1024**2
        ):
            result["preview"] = (
                f"data:{mime};base64," + base64.b64encode(image).decode()
            )
    return result


def extract(url, size, ext, meter, deadline, inspect_id3=False):
    """仅在本次调用中使用签名地址，拒绝重定向和代理。"""
    with httpx.Client(trust_env=False, follow_redirects=False) as client:
        return parse(Ranges(client, url, size, meter, deadline), ext, inspect_id3)
