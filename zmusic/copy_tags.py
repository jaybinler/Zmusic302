"""仅处理隔离副本。按容器映射标签并独立校验压缩音频数据。"""

import base64
import hashlib
import io
import re

from mutagen import id3
from mutagen.flac import FLAC, Picture
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from PIL import Image

from . import id3_dates
from .copy_check import CopyError, step

# 字段 → ID3、Vorbis Comment、iTunes atom
TAGS = {
    "title": ("TIT2", "title", "©nam"),
    "artist": ("TPE1", "artist", "©ART"),
    "album": ("TALB", "album", "©alb"),
    "albumArtist": ("TPE2", "albumartist", "aART"),
    "year": ("TDRC", "date", "©day"),
    "genre": ("TCON", "genre", "©gen"),
    "composer": ("TCOM", "composer", "©wrt"),
    "lyricist": ("TEXT", "lyricist", "----:com.apple.iTunes:LYRICIST"),
    "track": ("TRCK", "tracknumber", "trkn"),
    "discNumber": ("TPOS", "discnumber", "disk"),
    "lyrics": ("USLT", "lyrics", "©lyr"),
}
FORMATS = {".mp3": MP3, ".flac": FLAC, ".m4a": MP4}


def picture(uri):
    """只接受已验证、大小受限的 JPEG 或 PNG，原样保留图片字节。"""
    if len(uri) > 12_000_000:
        raise ValueError
    head, encoded = uri.split(",", 1)
    raw = base64.b64decode(encoded, validate=True)
    with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG"]) as image:
        mime = Image.MIME[image.format]
        if head != f"data:{mime};base64" or image.width * image.height > 24_000_000:
            raise ValueError
        image.verify()
    return mime, raw


def _images(song):
    if isinstance(song, MP4):
        return list(song.tags.get("covr", []))
    pics = song.pictures if isinstance(song, FLAC) else song.tags.getall("APIC")
    return [p.data for p in pics if p.type == 3]


def _load(path):
    song = FORMATS[path.suffix.lower()](path)
    if song.tags is None:
        song.add_tags()
    return song


def read(path):
    """返回单值字段和多值冲突，禁止将多个原始署名静默压平。"""
    song = _load(path)
    result, conflicts = {}, set()
    for key, (frame, comment, atom) in TAGS.items():
        if isinstance(song, MP3):
            frames = song.tags.getall(frame)
            if key == "lyrics" and song.tags.getall("SYLT"):
                conflicts.add(key)
            values = (
                [str(f.text) for f in frames]
                if key == "lyrics"
                else [str(v) for f in frames for v in f.text]
            )
        elif isinstance(song, FLAC):
            values = song.tags.get(comment, [])
        else:
            values = song.tags.get(atom, [])
            if key in ("track", "discNumber"):
                values = [
                    str(n) + (f"/{total}" if total else "") for n, total in values
                ]
            if key == "lyricist":
                values = [v.decode("utf8") for v in values]
        if len(values) > 1:
            conflicts.add(key)
        if values:
            result[key] = str(values[0])
    images = _images(song)
    if len(images) > 1:
        conflicts.add("coverArt")
    if images:
        result["coverArt"] = hashlib.sha256(images[0]).hexdigest()
    return result, conflicts


def _cover(song, uri):
    mime, data = picture(uri)
    if isinstance(song, MP4):
        fmt = MP4Cover.FORMAT_JPEG if mime == "image/jpeg" else MP4Cover.FORMAT_PNG
        song.tags["covr"] = [MP4Cover(data, imageformat=fmt)]
    elif isinstance(song, FLAC):
        keep = [p for p in song.pictures if p.type != 3]
        song.clear_pictures()
        for pic in keep:
            song.add_picture(pic)
        pic = Picture()
        pic.data, pic.mime, pic.type = data, mime, 3
        song.add_picture(pic)
    else:
        keep = [p for p in song.tags.getall("APIC") if p.type != 3]
        desc = "Cover"
        while any(p.desc == desc for p in keep):
            desc += " "
        song.tags.setall(
            "APIC",
            [*keep, id3.APIC(encoding=3, mime=mime, type=3, desc=desc, data=data)],
        )


def _summary(key, value):
    if value is None:
        return "缺失"
    if not value.strip():
        return "空"
    if key == "year" and re.fullmatch(r"[0-9T:/ .-]{1,32}", value):
        return value
    return f"{len(value)} 字符 · 摘要 {hashlib.sha256(value.encode('utf8', errors='replace')).hexdigest()[:10]}"


def _mismatch(
    path, fields, changes, original, expected, actual, prior, current, conflicts
):
    blocked = actual is None
    reason = "字段不一致"
    if blocked:
        reason = "字段存在多个值" if fields & conflicts else "年份覆盖风险"
    error = CopyError(
        "写入前检查" if blocked else "回读标签",
        reason + " · " + ", ".join(sorted(fields)),
        "请复核完整日期、异常年份或冲突的 ID3 标签"
        if prior and "year" in fields
        else "请检查该格式的多值、编码和标签兼容性",
        shared=False,
    )
    kind = path.suffix[1:].upper()
    error.detail["comparison"] = {
        "before": prior.version if prior else kind,
        "after": "未写入" if blocked else current.version if current else kind,
        "fields": [
            {
                "field": key,
                "planned": key in changes,
                "conflict": key in conflicts,
                "original": _summary(key, original.get(key)),
                "expected": _summary(key, expected.get(key)),
                "actual": "未写入" if blocked else _summary(key, actual.get(key)),
            }
            for key in sorted(fields)
        ],
    }
    if prior and "year" in fields:
        error.detail["comparison"].update(
            dateBefore=prior.describe(),
            dateAfter=current.describe() if current else "未写入",
        )
    return error


def write_copy(path, changes):
    """只更新指定字段，回读核对所有映射字段和压缩音频区。调用者必须提供副本。"""
    with step("读取副本音频区"):
        before = audio_hash(path)
    with step("读取副本原标签"):
        expected, conflicts = read(path)
        song = _load(path)
        original = expected.copy()
        prior = id3_dates.inspect(path, song) if isinstance(song, MP3) else None
        blocked = conflicts.intersection(changes)
        if (
            prior
            and "year" in changes
            and (
                not prior.can_replace()
                or not re.fullmatch(r"[1-9][0-9]{3}", changes["year"])
            )
        ):
            blocked.add("year")
        if blocked:
            raise _mismatch(
                path,
                blocked,
                changes,
                original,
                original | changes,
                None,
                prior,
                None,
                conflicts,
            )
        if prior and prior.version == "ID3v1":
            song.tags.delall("TDRC")
    with step("写入标签及封面"):
        _save(song, path, changes, expected)
        if prior:
            prior.restore_legacy(path, changes)
    with step("回读标签"):
        actual, remaining = read(path)
        current = id3_dates.inspect(path) if prior else None
        fields = {
            k
            for k in actual.keys() | expected.keys()
            if actual.get(k) != expected.get(k)
        }
        if prior:
            if "year" in changes:
                if not current.matches(changes["year"], bool(prior.legacy)):
                    fields.add("year")
            elif prior.protected() != current.protected():
                fields.add("year")
            elif (
                prior.protected() == ((), b"")
                and not expected.get("year", "").strip()
                and not actual.get("year", "").strip()
            ):
                fields.discard("year")
        fields.update(remaining ^ conflicts)
        if fields:
            raise _mismatch(
                path,
                fields,
                changes,
                original,
                expected,
                actual,
                prior,
                current,
                conflicts | remaining,
            )
    with step("校验音频区"):
        if audio_hash(path) != before:
            raise CopyError(
                "校验音频区",
                "写入前后音频摘要不一致",
                "已阻止发布该副本，请检查文件格式",
                shared=False,
            )


def _save(song, path, changes, expected):
    for key, value in changes.items():
        if key == "coverArt":
            _cover(song, value)
            expected[key] = hashlib.sha256(picture(value)[1]).hexdigest()
            continue
        expected[key] = value
        frame, comment, atom = TAGS[key]
        if isinstance(song, MP3):
            if key == "year":
                id3_dates.set_year(song.tags, value)
                continue
            if key == "lyrics":
                prior = song.tags.getall("USLT")
                entry = id3.USLT(
                    encoding=3,
                    lang=prior[0].lang if prior else "und",
                    desc=prior[0].desc if prior else "",
                    text=value,
                )
            else:
                entry = id3.Frames[frame](encoding=3, text=[value])
            song.tags.setall(frame, [entry])
        elif isinstance(song, FLAC):
            song.tags[comment] = [value]
        elif key in ("track", "discNumber"):
            n, _, total = value.partition("/")
            song.tags[atom] = [(int(n), int(total or 0))]
        elif key == "lyricist":
            song.tags[atom] = [MP4FreeForm(value.encode("utf8"))]
        else:
            song.tags[atom] = [value]
    if isinstance(song, MP3):
        song.tags.save(
            path, v2_version=3 if song.tags.version[1] == 3 else 4, v1=1, v23_sep=None
        )
    else:
        song.save()


def _regions(stream, size, suffix):
    if suffix == ".m4a":
        while stream.tell() < size:
            start = stream.tell()
            length = int.from_bytes(stream.read(4), "big")
            kind = stream.read(4)
            if length == 1:
                length = int.from_bytes(stream.read(8), "big")
            end = start + length if length else size
            if end < stream.tell() or end > size:
                raise ValueError
            if kind == b"mdat":
                yield end - stream.tell()
            stream.seek(end)
        return
    if suffix == ".mp3":
        stream.seek(-128, 2)
        if stream.read(3) == b"TAG":
            size -= 128
        stream.seek(0)
        if stream.read(3) == b"ID3":
            stream.seek(6)
            length = 0
            for byte in stream.read(4):
                if byte >= 128:
                    raise ValueError
                length = length * 128 + byte
            stream.seek(10 + length)
        else:
            stream.seek(0)
    else:
        if stream.read(4) != b"fLaC":
            raise ValueError
        while True:
            header = stream.read(4)
            if len(header) != 4:
                raise ValueError
            stream.seek(int.from_bytes(header[1:], "big"), 1)
            if header[0] & 128:
                break
    yield size - stream.tell()


def audio_hash(path):
    """流式校验 MP3 非 ID3 数据、FLAC 帧或 M4A 所有 mdat，不解码、不转码。"""
    h = hashlib.sha256()
    count = 0
    with path.open("rb") as stream:
        for remaining in _regions(stream, path.stat().st_size, path.suffix.lower()):
            if remaining <= 0:
                raise ValueError
            count += remaining
            while remaining:
                block = stream.read(min(remaining, 1024 * 1024))
                if not block:
                    raise ValueError
                remaining -= len(block)
                h.update(block)
    if not count:
        raise ValueError
    return h.hexdigest()
