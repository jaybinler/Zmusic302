"""标签判定的共享规则。所有转换均生成派生值，不改变证据。"""

import re
import unicodedata
from datetime import date
from decimal import Decimal
from functools import lru_cache

VERSION = "0.3.5-1"
NUMERIC = ("duration", "year", "track", "discNumber")
TEXT = ("title", "artist", "album", "albumArtist")
FIELDS = TEXT + NUMERIC


@lru_cache(maxsize=4096)
def number(key, text):
    """返回统一单位的数值，格式非法或越界时返回空串。"""
    if len(text) > 32:
        return ""
    text = unicodedata.normalize("NFKC", text).strip().casefold()
    if key == "year":
        if text in ("0", "0000"):
            return "0"
        if not re.fullmatch(
            r"\d{4}(?:([./-])\d{1,2}(?:\1\d{1,2})?|年(?:\d{1,2}月(?:\d{1,2}日?)?)?)?",
            text,
        ):
            return ""
        try:
            d = date(*map(int, (re.findall(r"\d+", text) + ["1", "1"])[:3]))
        except ValueError:
            return ""
        return str(d.year) if d.year >= 1000 else ""
    if key in ("track", "discNumber"):
        match = re.fullmatch(r"(\d+)(?:\s*/\s*(\d+))?", text)
        if (
            match
            and int(match[1]) <= 999
            and (not match[2] or int(match[1]) <= int(match[2]) <= 999)
        ):
            return str(int(match[1]))
    if key == "duration":
        match = re.fullmatch(r"(?:(\d+):)?(\d+(?:\.\d+)?)\s*(?:s|秒)?", text)
        if match and (not match[1] or Decimal(match[2]) < 60):
            return format(Decimal(match[2]) + 60 * int(match[1] or 0), "f")
    return ""


def validity(key, value):
    """未核验由来源层处理，空值、零值和非法格式分别计数。"""
    if value is None or not str(value).strip():
        return "缺失"
    if key in NUMERIC:
        n = number(key, str(value))
        return "无效" if not n else "零值" if Decimal(n) == 0 else "有效"
    return "有效"


def legacy_valid(key, value):
    """仅用于重建 0.3.3 原始冲突分母。"""
    if not value:
        return False
    if key not in NUMERIC:
        return True
    try:
        n = int(value.split("/")[0])
    except ValueError:
        return False
    return n > 0 and (key != "year" or 1000 <= n <= 9999)


@lru_cache(maxsize=4096)
def decoding(text):
    """严格往返检测。文本可逆不等于已证实原文件编码。"""
    if not text:
        return "", ""
    if text.startswith("ÿ") and len(text) > 1 and ord(text[1]) & 255 == 254:
        raw = text.encode("utf-16le")
        # 仅处理 FF 00 FE 模式，补出的尾字节始终需要复核。
        payload = raw[3:] + b"\0"
        try:
            value = payload.decode("utf-16le").removesuffix("\0")
            if (
                value.isprintable()
                and re.fullmatch(r"[\u3400-\u9fff]{2,}|[0-9]{1,3}", value)
                and payload.decode("utf-16le").encode("utf-16le") == payload
            ):
                return value, "UTF-16 字节错位，补尾字节推测，需核实"
        except UnicodeError:
            pass
    if text.startswith(("ÿþ", "þÿ")):
        try:
            data = text.encode("latin1")
            codec = "utf-16-le" if data.startswith(b"\xff\xfe") else "utf-16-be"
            value = data[2:].decode(codec)
            if value and value.isprintable() and value.encode(codec) == data[2:]:
                return value, "UTF-16 BOM 严格往返"
        except UnicodeError:
            pass
        return "", "UTF-16 BOM 异常，需原始字节"
    if re.search(r"\ufffd|\?{3,}|[\x00-\x08\x0b-\x1f]", text):
        return "", "替换符、占位或控制字符，需原始字节"
    if text.startswith(("\ufeff", "\ufffe", "ÿþ", "þÿ", "ÿ", "ヾ")) or "\ufffe" in text:
        return "", "疑似 UTF-16 或 BOM 异常，需原始字节"
    # 避免把外文单个重音字母和相邻 ASCII 误拼成 GBK 汉字。
    if text.isascii() or not re.search(r"[\x80-\xff]{2}", text):
        return "", ""
    try:
        raw = text.encode("latin1")
        decoded = raw.decode("gbk")
        if decoded.encode("gbk") == raw and re.search(r"[\u3400-\u9fff]", decoded):
            return decoded, "Latin-1 → GBK 严格往返"
    except UnicodeError:
        pass
    if re.search(r"[\x80-\xff]{4,}", text):
        return "", "混合编码或外文，需原始字节"
    return "", ""


def inspect_field(key, left, right):
    """只在独立目标逐字一致时确认编码解释，其他候选保留复核。"""
    candidate, reason = (
        decoding(left or "")
        if key in TEXT or key in ("track", "discNumber")
        else ("", "")
    )
    # 部分繁体 GBK 双字节的尾字节是 ASCII。弱信号只有在目标文本反向编码也吻合时才采用。
    if (
        not candidate
        and not reason
        and key in TEXT
        and left
        and right
        and re.search(r"[\x80-\x9f·]", left)
        and re.search(r"[\u3400-\u9fff]", right)
    ):
        try:
            raw = left.encode("latin1")
            if right.encode("gbk") == raw and raw.decode("gbk") == right:
                candidate, reason = right, "Latin-1 → GBK 双向核对"
        except UnicodeError:
            pass
    if "字节错位" in reason:
        return candidate, "待核实", reason
    if candidate and candidate == right:
        return candidate, "高", reason + "，与目标逐字一致"
    value = candidate or left
    if value and right and value != right and key in TEXT:
        short, long = sorted((value, right), key=len)
        if long.startswith(short):
            suffix = long[len(short) :]
            hint = (
                "附加描述或版本差异"
                if re.search(
                    r"盘|碟|版|live|disc|remaster|翻唱|伴奏", suffix, re.IGNORECASE
                )
                else "疑似截断，需检查字段长度"
            )
            reason = "；".join(filter(None, (reason, hint)))
    if (
        value
        and not right
        and key in TEXT
        and (len(value) == 30 or len(value.encode("utf8")) == 30)
    ):
        reason = reason or "疑似定长字段截断，需检查标签来源"
    return candidate, "待核实" if reason else "", reason


def diagnosis(key, left, right, evidence, candidate):
    """结合字段证据判断风险，不据长度或盘别说明推断两首歌曲相同。"""
    value = candidate or left or ""
    if not value:
        return ""
    if (
        key in TEXT
        and evidence.startswith("优先 ID3v1 · 30/30")
        and right
        and right != value
        and right.startswith(value)
    ):
        return "ID3v1 满长截断，保留完整详情"
    if key == "album" and right and value != right:
        short, long = sorted((value, right), key=len)
        if long.startswith(short) and long[len(short) :].strip() in (
            "英文盘",
            "中文盘",
            "日文盘",
            "国语盘",
        ):
            suffix = long[len(short) :].strip()
            if {
                "英文盘": "english",
                "中文盘": "chinese",
                "日文盘": "japanese",
                "国语盘": "mandarin",
            }[suffix] in short.lower():
                return "语言附加说明，保留完整详情"
        pattern = r"(?:disc|cd|disk)\s*\d+|第\s*\d+\s*[碟盘]|现场|live|重制|remaster|翻唱|伴奏|英文盘|中文盘|日文盘|国语盘"
        if set(re.findall(pattern, value.lower())) != set(
            re.findall(pattern, right.lower())
        ):
            return "盘别或版本冲突，需人工核对"
    if candidate and key in TEXT and left and decoding(left)[1].startswith("Latin-1"):
        if evidence.startswith("优先 ID3v1"):
            return "ID3v1 无编码声明，GBK 往返"
        if "LATIN1" in evidence:
            return "ID3v2 声明 LATIN1，GBK 往返"
    return ""


def safe_candidate(key, left, right):
    """要求来源有效、目标明确缺失且无未核实的异常证据。"""
    return (
        right == ""
        and validity(key, left) == "有效"
        and not inspect_field(key, str(left), right)[2]
    )
