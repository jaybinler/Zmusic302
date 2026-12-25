"""仅向已校验的 CDN 请求标签需要的区间，解析工作在线程中运行。"""

import base64
import io
import time

import httpx
from mutagen import MutagenError
from mutagen.flac import FLAC
from mutagen.id3 import ID3, ID3NoHeaderError
from mutagen.mp3 import BitrateMode, HeaderNotFoundError, MPEGInfo
from mutagen.mp4 import MP4

from .gateway import _image_type
from .settings import Failure

LIMIT = 8 * 1024**2
BLOCK = 65536
UA = "ZMusic302-Library"


class Meter(list):
    """沿用字节计数接口，向读取线程传递取消状态并回传诊断。"""

    def __init__(self, cancelled):
        super().__init__([0, 0])
        self.cancelled = cancelled
        self.probe = {}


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
        self.limit = LIMIT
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
        if isinstance(self.meter, Meter) and self.meter.cancelled():
            raise Failure(409, "cancelled")
        if start in self.blocks:
            return self.blocks[start]
        count = min(BLOCK, self.length - start)
        if self.meter[0] + count >= self.length or self.meter[0] + count > self.limit:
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


def _sources(v2, tail, names, keys):
    """按标签版本列出可追溯字段，不保留原始字节。"""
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


def _signature(data):
    if data.startswith(b"fLaC"):
        return "flac"
    if data[4:8] == b"ftyp":
        return "m4a"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "wav"
    if data.startswith(b"OggS"):
        return "ogg"
    if data.startswith(b"ID3"):
        return "id3"
    try:
        if not MPEGInfo(io.BytesIO(data)).sketchy:
            return "mp3"
    except HeaderNotFoundError:
        pass
    return "未知"


def _audio_start(header):
    if not header.startswith(b"ID3"):
        return 0
    if len(header) < 10 or max(header[6:10]) >= 128:
        raise Failure(422, "invalid_audio_tags")
    size = 10 + sum(v << (7 * i) for i, v in enumerate(reversed(header[6:10])))
    if size > LIMIT:
        raise Failure(422, "range_limit")
    return size


def _duration(stream, header, result, notes, has_tags):
    stream.seek(0, 2)
    size = stream.tell()
    offset = 0 if notes.get("标签异常") else _audio_start(header)
    start = max(BLOCK - 512, offset)
    for pos in (0, start):
        if pos:
            if pos >= size:
                break
            stream.seek(pos)
            try:
                data = stream.read(BLOCK)
            except Failure as exc:
                if exc.code != "range_limit":
                    raise
                notes["duration"] = "二次探测预算不足"
                if not has_tags:
                    raise
                return
            notes["探测"] += f" · 二次偏移 {pos} · 窗口 {len(data)} 字节"
        else:
            data = (b"\0" * 3 + header[3:]) if notes.get("标签异常") else header
        try:
            info = MPEGInfo(io.BytesIO(data))
        except HeaderNotFoundError:
            continue
        if info.sketchy or not info.bitrate:
            notes["duration"] = "帧数或码率不可靠"
            continue
        if info.bitrate_mode == BitrateMode.UNKNOWN:
            length = (size - pos - info.frame_offset) * 8 / info.bitrate
        elif pos and pos != offset:
            notes["duration"] = "非首帧无法验证变码率时长"
            return
        else:
            length = info.length
        if round(length) > 0:
            result["duration"] = str(round(length))
            notes.pop("duration", None)
            notes["探测"] += f" · MPEG 帧 {pos + info.frame_offset}"
        else:
            notes["duration"] = "时长不足或无效"
        return
    notes.setdefault("duration", "探测范围内未找到 MPEG 帧")
    if not has_tags and not header.startswith(b"ID3"):
        raise Failure(422, "invalid_audio_no_frame")


def parse(stream, ext, inspect_id3=False):
    """识别容器并记录有限探测结果，网络、取消和预算错误按原类型传播。"""
    meter = getattr(stream, "meter", None)
    notes = {}
    if isinstance(meter, Meter):
        meter.probe = notes
    try:
        stream.seek(0)
        header = stream.read(BLOCK)
        fmt = _signature(header)
        notes["探测"] = (
            f"扩展名 {ext} · 文件头 {fmt} · 偏移 0 · 窗口 {len(header)} 字节"
        )
        if fmt not in ("未知", "id3", ext):
            raise Failure(422, "invalid_audio_format_mismatch")
        stream.seek(0)
        result = _parse(stream, ext, inspect_id3, header, notes)
        if "duration" not in result:
            notes.setdefault("duration", "容器无有效时长")
        result["_evidence"] = notes
        return result
    except (TimeoutError, httpx.TimeoutException):
        notes["停止"] = "读取超时"
        raise
    except MutagenError:
        notes["停止"] = "标签或容器解析异常"
        raise Failure(
            422, "invalid_audio_tags" if ext == "mp3" else "invalid_audio_container"
        ) from None
    except Failure as exc:
        notes["停止"] = exc.code
        raise
    finally:
        if meter is not None:
            notes["读取字节"] = str(meter[0])


def _mp3_tags(stream, header, notes, inspect):
    """独立读取两个标签区。异常声明长度不参与 seek 或分配。"""
    stream.seek(0, 2)
    size = stream.tell()
    v2, tail, merged = {}, b"", {}
    error = ""
    if header.startswith(b"ID3"):
        if len(header) < 10:
            error = "头部截断"
        else:
            major, minor, flags = header[3:6]
            notes["ID3v2"] = (
                f"2.{major}.{minor} · 标志 0x{flags:02x} · 长度字节 {header[6:10].hex()}"
            )
            if (
                major not in (2, 3, 4)
                or minor == 255
                or flags & {2: 63, 3: 31, 4: 15}[major]
            ):
                error = "非标准标签头"
            elif max(header[6:10]) >= 128:
                error = "长度编码异常"
            else:
                try:
                    start = _audio_start(header)
                    notes["ID3v2"] += f" · 声明 {start - 10} 字节"
                    if start > size:
                        error = "长度越界"
                    else:
                        stream.seek(0)
                        v2 = ID3(stream, load_v1=False)
                        merged.update(v2)
                except Failure as exc:
                    if exc.code != "range_limit":
                        raise
                    error = "读取受限"
                except (MutagenError, ValueError, IndexError, OverflowError):
                    error = "解析失败"
        notes["ID3v2"] = notes.get("ID3v2", "") + " · " + (error or "校验通过")
    if error:
        notes["标签异常"] = error
    if size >= 128 and (inspect or not v2 or error):
        stream.seek(-128, 2)
        try:
            tail = stream.read(128)
            if tail.startswith(b"TAG"):
                legacy = ID3(io.BytesIO(bytes(256) + tail))
                for k, v in legacy.items():
                    merged.setdefault(k, v)
                notes["ID3v1"] = "已解析"
            else:
                notes["ID3v1"] = "未检出"
        except ID3NoHeaderError:
            notes["ID3v1"] = "无法解析"
        except Failure as exc:
            if exc.code != "range_limit":
                raise
            notes["ID3v1"] = "读取受限"
    return merged, v2, tail


def _parse(stream, ext, inspect_id3, header, notes):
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
        meter = getattr(stream, "meter", [0])
        before = meter[0]
        tags, v2, tail = _mp3_tags(stream, header, notes, inspect_id3)
        notes["探测"] += (
            " · "
            + notes.get("ID3v2", "无 ID3v2")
            + " · ID3v1 "
            + notes.get("ID3v1", "未取样")
            + f" · 标签追加读取 {meter[0] - before} 字节"
        )
        if "ID3v1" in notes:
            notes["探测"] += (
                f" · 尾部偏移 {stream.length - 128}"
                if hasattr(stream, "length")
                else ""
            )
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
        from .identifiers import extract as read_ids

        ids = read_ids(tags)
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
    from .identifiers import extract as read_ids

    result = ids if ext == "mp3" else read_ids(tags)
    for key, name in zip(keys, names):
        values = tags.get(name)
        if values:
            value = values[0]
            if isinstance(value, tuple):
                value = value[0]
            result[key] = str(value).strip()[: 32000 if key == "lyrics" else 512]
    if ext == "mp3":
        before = meter[0]
        try:
            _duration(stream, header, result, notes, bool(tags))
        finally:
            notes["探测"] += f" · MPEG 追加读取 {meter[0] - before} 字节 · " + (
                "时长成功"
                if "duration" in result
                else notes.get("duration", "探测失败")
            )
        if notes.get("标签异常") and not result and not images:
            raise Failure(
                422,
                "range_limit"
                if notes["标签异常"] == "读取受限"
                else "invalid_audio_tags",
            )
    elif audio.info.length:
        result["duration"] = str(round(audio.info.length))
    if ext == "mp3" and (inspect_id3 or notes.get("标签异常")):
        notes.update(_sources(v2, tail, names, keys))
        notes["核查"] = "已取样，未检出该字段"
    else:
        notes["核查"] = "未取样" if ext == "mp3" else "非 MP3"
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
