"""D07 只读判定。未人工采纳的在线候选不参与覆盖。"""

import hashlib
import re

from PIL import Image

from . import copy_tags, matching, quality, rules

_FOREIGN = re.compile(r"[\u3040-\u30ff\uac00-\ud7af\uff66-\uff9f]")
_CHINESE = re.compile(r"[这這們们吗嗎麼裡爱声樂乐聽听說说與与还讓让为妳]")
_BAD = re.compile(r"[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f]|\?{3,}")


def _text(old, confirmed, evidence, locked, foreign):
    if locked and not confirmed:
        return old, "空值已锁定", False
    if confirmed:
        if _BAD.search(confirmed) or rules.decoding(confirmed)[1]:
            return confirmed, "确认值仍有编码疑点", True
        if _FOREIGN.search(confirmed):
            return confirmed, "资料库确认，保留外语", False
        simple = quality.simplified(confirmed)
        if simple != confirmed:
            if locked:
                return simple, "简体化与锁定值冲突", True
            if foreign or not _CHINESE.search(confirmed):
                return simple, "中文与外语汉字待区分", True
            return simple, "资料库确认并转简体", False
        return confirmed, "资料库确认", False
    if not old:
        return old, "", False
    decoded, reason = rules.decoding(old)
    if _BAD.search(old) or (reason and not decoded):
        return old, reason or "不可逆损坏", True
    if _FOREIGN.search(old):
        return old, "保留外语", False
    candidate = decoded or old
    target = quality.simplified(candidate)
    if decoded:
        return (
            target,
            reason,
            foreign or "错位" in reason or evidence not in (candidate, target),
        )
    if old != target:
        return target, "繁体转简体", foreign or not _CHINESE.search(old)
    return old, "", False


def names(relative):
    """逐段建议名称，不产生文件操作，也不将建议路径传给副本写入器。"""
    parts = [*relative.parts[:-1], relative.stem]
    result = []
    for i, part in enumerate(parts):
        target, reason, review = _text(part, "", None, False, False)
        if target != part or review:
            suffix = relative.suffix if i == len(parts) - 1 else ""
            result.append(
                {
                    "old": part + suffix,
                    "target": target + suffix,
                    "reason": reason,
                    "review": review,
                }
            )
    return result


def _lyrics(prior, value, locked, foreign):
    if len(value) > 32000 or _BAD.search(value):
        return value, "歌词过长或存在损坏", True
    if matching.STAMP.search(prior) and not matching.STAMP.search(value):
        return value, "新歌词缺失原时间轴", True
    if _FOREIGN.search(value):
        return value, "保留外语歌词及时间轴", False
    simple = quality.simplified(value)
    if simple != value and (locked or foreign or not _CHINESE.search(value)):
        return simple, "歌词简体化需复核语言或锁定值", True
    if matching.STAMP.findall(simple) != matching.STAMP.findall(value):
        return value, "歌词时间轴变化", True
    return simple, "已确认歌词，嵌入并导出 LRC", False


def _versions(text):
    return set(matching.VERSION.findall(quality.simplified(text).casefold()))


def _number(key, old, value):
    number = rules.number(key, value)
    if not number or number == "0":
        return value, "数值无效", True
    if number == rules.number(key, old) and "/" not in value:
        return old, "", False
    if key == "year":
        return number, "资料库确认", len(old) > 4 or len(value) > 4
    _, _, total = value.partition("/")
    original = old.partition("/")[2]
    if total and original and original != total:
        return value, "总数冲突", True
    total = total or original
    result = number + ("/" + total if total else "")
    return result, "资料库确认，保留总数", not bool(rules.number(key, result))


def _short(key, value):
    if key == "coverArt":
        return ("图片 " + value[:12]) if value else ""
    return value if len(value) <= 100 else value[:96] + "…"


def plan(old, conflicts, confirmed, locked, evidence):
    """返回展示差异和仅供服务器使用的写入值。年份风险单独跳过，其他歧义仍暂停整曲。"""
    rows, changes = [], {}
    foreign = any(
        _FOREIGN.search(str(old.get(k, "")))
        for k in ("title", "artist", "album", "albumArtist")
    )
    for key in (*copy_tags.TAGS, "coverArt"):
        prior = str(old.get(key) or "")
        value = str(confirmed.get(key) or "")
        if key in confirmed and not value.strip():
            if key in locked and not value:
                continue
            target, reason, review = prior, "确认资源不可用", True
        elif key == "coverArt":
            if not value:
                continue
            try:
                target = hashlib.sha256(copy_tags.picture(value)[1]).hexdigest()
            except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
                target, reason, review = "", "图片损坏或格式不支持", True
            else:
                reason, review = "资料库确认的封面", False
        elif key in ("year", "track", "discNumber"):
            if not value:
                continue
            target, reason, review = _number(key, prior, value)
        elif key == "lyrics":
            if not value:
                continue
            target, reason, review = _lyrics(prior, value, key in locked, foreign)
        else:
            target, reason, review = _text(
                prior, value, evidence.get(key), key in locked, foreign
            )
        if key in conflicts and (value or target != prior):
            reason, review = "已有多个值或同步帧，需确认保留方式", True
        if (
            key in ("title", "album")
            and prior
            and value
            and _versions(prior) != _versions(target)
        ):
            reason, review = "录音或发行版本标识冲突", True
        if target == prior and not review and key != "lyrics":
            continue
        if not review:
            changes[key] = value if key == "coverArt" else target
        rows.append(
            {
                "field": key,
                "old": _short(key, prior),
                "target": _short(key, target),
                "reason": reason,
                "review": review,
                "source": "锁定"
                if key in locked
                else "已确认"
                if key in confirmed
                else "原标签",
            }
        )
    return rows, {} if any(
        r["review"] and r["field"] != "year" for r in rows
    ) else changes
