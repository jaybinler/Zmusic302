"""保留未计划修改的 ID3 日期，包括 Mutagen 无法解释的非空原始帧。"""

import re
from dataclasses import dataclass

from mutagen import id3

from .copy_check import CopyError

DATE_IDS = {"TYER", "TDAT", "TIME", "TDRC"}
# 让 Mutagen 以 unknown_frames 原样携带日期，避免自动合并或丢弃异常日期。
_NATIVE = {key: frame for key, frame in id3.Frames.items() if key not in DATE_IDS}
_ENCODINGS = ("latin1", "utf-16", "utf-16-be", "utf-8")


def _legacy(path):
    with path.open("rb") as stream:
        stream.seek(-128, 2)
        tail = stream.read(128)
    return tail if tail.startswith(b"TAG") else b""


def _date_frame(raw):
    return raw[:4].decode("ascii", errors="replace") in DATE_IDS


def _text(raw):
    # 带转换标志的帧和无法严格解码的帧只作字节保留，不能认作空值。
    if len(raw) < 11 or raw[9] or raw[10] >= len(_ENCODINGS):
        return None
    try:
        return raw[11:].decode(_ENCODINGS[raw[10]]).rstrip("\0")
    except UnicodeError:
        return None


def _nonempty(raw):
    value = _text(raw)
    return value is None or bool(value.strip())


@dataclass(frozen=True)
class Dates:
    """保存一次写入前或回读后的版本、原始日期帧和旧版尾标签。"""

    version: str
    frames: tuple
    legacy: bytes

    @property
    def year(self):
        """原始 ID3v1 年份单独比较，不能靠 v2 的优先级隐藏异常。"""
        return self.legacy[93:97].rstrip(b"\0 ")

    def protected(self):
        """只忽略确定为空的单帧，保留多值、异常字节及完整日期。"""
        frames = self.frames
        if (
            len(frames) == 1
            and frames[0][:4] in (b"TYER", b"TDRC")
            and not _nonempty(frames[0])
        ):
            frames = ()
        return frames, self.year

    def describe(self):
        """只展示日期形态，避免把损坏帧中的任意文本带入管理响应。"""
        parts = []
        for raw in self.frames[:4]:
            label = raw[:4].decode("ascii")
            text = _text(raw)
            if text is not None and not text.strip():
                value = "空"
            elif text and re.fullmatch(r"[0-9T:/ .-]{1,32}", text):
                value = text
            else:
                value = "非空异常或无法解析"
            parts.append(f"{label}={value}")
        if self.legacy:
            year = self.year
            parts.append(
                "ID3v1="
                + (year.decode() if year.isdigit() else "非空异常" if year else "空")
            )
        return " · ".join(parts) or "无日期帧"

    def can_replace(self):
        """明确写年份也不能截断日期、覆盖异常值或合并相互冲突的年份。"""
        if len(self.frames) > 1:
            return False
        values = [self.year.decode("latin1")] if self.year else []
        for raw in self.frames:
            if raw[:4] not in (b"TYER", b"TDRC"):
                return False
            if _nonempty(raw):
                values.append(_text(raw))
        return len(set(values)) <= 1 and all(
            re.fullmatch(r"[1-9][0-9]{3}", v or "") for v in values
        )

    def matches(self, value, had_legacy):
        """核对原生年份帧和已有尾标签。"""
        kind = b"TYER" if self.version.startswith("ID3v2.3") else b"TDRC"
        return (
            len(self.frames) == 1
            and self.frames[0][:4] == kind
            and _text(self.frames[0]) == value
            and (not had_legacy or self.year == value.encode("ascii"))
        )

    def restore_legacy(self, path, changes):
        """保留旧版未修改字段的原始字节，尤其是与 v2 不同的年份。"""
        if not self.legacy:
            return
        current = _legacy(path)
        if not current:
            raise CopyError(
                "保留 ID3v1", "原有尾标签丢失", "请复核文件格式", shared=False
            )
        tail = bytearray(self.legacy)
        for key, start, end in (
            ("title", 3, 33),
            ("artist", 33, 63),
            ("album", 63, 93),
            ("year", 93, 97),
            ("track", 125, 127),
            ("genre", 127, 128),
        ):
            if key in changes:
                tail[start:end] = current[start:end]
        with path.open("r+b") as stream:
            stream.seek(-128, 2)
            stream.write(tail)


def inspect(path, song=None):
    """读取原生日期证据。提供 MP3 对象时切换到同版本的无转换写入视图。"""
    legacy = _legacy(path)
    with path.open("rb") as stream:
        header = stream.read(5)
    if not header.startswith(b"ID3"):
        return Dates("ID3v1" if legacy else "无 ID3", (), legacy)
    version = f"ID3v2.{header[3]}"
    if legacy:
        version += " + ID3v1"
    if header[3] not in (3, 4):
        raise CopyError(
            "读取副本原标签",
            f"{version} 不支持无损日期保留",
            "请人工复核旧版标签",
            shared=False,
        )
    native = id3.ID3(path, translate=False, load_v1=False, known_frames=_NATIVE)
    dates = tuple(raw for raw in native.unknown_frames if _date_frame(raw))
    if song is not None:
        song.tags = native
    return Dates(version, dates, legacy)


def set_year(tags, value):
    """仅在通过日期保护检查后替换年份，按原生版本选用 TYER 或 TDRC。"""
    tags.delall("TDRC")
    tags.unknown_frames = [raw for raw in tags.unknown_frames if not _date_frame(raw)]
    frame = id3.TYER if tags.version[:2] == (2, 3) else id3.TDRC
    tags.add(frame(encoding=0, text=[value]))
