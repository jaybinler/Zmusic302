"""只把容器内已枚举的文件映射到资料库身份。上游路径永不用于打开本地文件。"""

import os
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from . import copy_tags
from .storage import digest


def prefixes(cfg):
    """沿用已启用的来源，去重后按最长路径优先。远端目的目录不参与本地寻址。"""
    rules = {}
    for mapping in cfg.mappings:
        for prefix, kind in mapping.sources():
            rules.setdefault(prefix, f"{mapping.name} · {kind}")
    rules.setdefault("", "相对路径")
    rules.setdefault("/", "根目录相对路径")
    return tuple(sorted(rules.items(), key=lambda pair: len(pair[0]), reverse=True))


def stamp(path, root):
    """限制真实路径在只读根目录内，记录执行前后需要复核的文件属性。"""
    if (
        path.resolve(strict=True) != path
        or not path.is_relative_to(root)
        or not path.is_file()
    ):
        raise ValueError
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


@dataclass(frozen=True)
class File:
    """同一本地文件的身份集合仅在此次扫描内生效。"""

    path: Path
    stamp: tuple
    origins: dict


class Index:
    """按相对路径枚举一次，建立多种精确身份及只供解释的目录摘要。"""

    def __init__(self, root, rules, scope):
        self.root = root
        self.rules = rules
        self.files = {}
        self.by_name = defaultdict(list)
        self.aliases = {}
        self.matches = defaultdict(list)
        self.folders = set()
        self.skipped = 0
        if root:
            self._walk(scope)

    def _skip(self, _):
        self.skipped += 1

    def _walk(self, scope):
        for folder, dirs, files in os.walk(self.root, onerror=self._skip):
            base = Path(folder)
            safe = []
            for name in dirs:
                if name.casefold() == "music_bak" or name.startswith(".z302-"):
                    continue
                sub = base / name
                try:
                    if not sub.is_symlink() and sub.resolve(strict=True) == sub:
                        safe.append(name)
                        continue
                except (OSError, RuntimeError):
                    pass
                self.skipped += 1
            dirs[:] = safe
            for name in files:
                path = base / name
                if path.suffix.lower() not in copy_tags.FORMATS:
                    continue
                try:
                    state = stamp(path, self.root)
                except (OSError, ValueError, RuntimeError):
                    self.skipped += 1
                    continue
                rel = path.relative_to(self.root).as_posix()
                origins = {}
                for prefix, label in self.rules:
                    full = (prefix.rstrip("/") + "/" if prefix else "") + rel
                    origins[digest(full, str(state[2]))] = label
                    self.folders.add(digest(scope, full.rpartition("/")[0]))
                file = File(path, state, origins)
                self.files[rel] = file
                self.by_name[rel.casefold()].append(file)
                for identity in origins:
                    self.matches[identity].append(file)

    def bind(self, db, scope):
        """按分区及原身份绑定忽略大小写的联合摘要，旧库无摘要时沿用原索引。"""
        if (
            not self.files
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='track_case_keys'"
            ).fetchone()
        ):
            return
        keys = defaultdict(list)
        for identity, folded in db.execute(
            """SELECT t.identity,k.folded FROM tracks t
            JOIN track_case_keys k ON k.track=t.id AND k.identity=t.identity WHERE t.scope=?""",
            (scope,),
        ):
            keys[folded].append(identity)
        if not keys:
            return
        for rel, file in self.files.items():
            for prefix, label in self.rules:
                full = (prefix.rstrip("/") + "/" if prefix else "") + rel
                for identity in keys.get(
                    digest(full.casefold(), str(file.stamp[2])), ()
                ):
                    if identity not in file.origins:
                        self.aliases.setdefault(identity, set()).add(prefix)
                        file.origins[identity] = label
                        self.matches[identity].append(file)
                    elif identity in self.aliases:
                        self.aliases[identity].add(prefix)

    def related(self, identity):
        """包含跨前缀别名，供数据库检查同一文件是否关联多条曲目。"""
        return {identity} | {
            key for f in self.matches.get(identity, ()) for key in f.origins
        }

    def miss(self, folder):
        """旧记录只有联合摘要，目录级证据不能证明文件大小错误。"""
        if not self.root:
            return "未挂载原曲目录"
        if not self.files:
            return "未发现支持的文件"
        if not folder:
            return "路径与大小未命中，缺少目录证据"
        if folder not in self.folders:
            return "目录未命中，请核对映射和目录层级"
        return "目录已命中，请核对文件名和大小"

    def explain(self, song, identity):
        """用单次授权的 getSong 结果定位失败环节，仅查询内存索引。"""
        path, size = song.get("path"), song.get("size")
        if not isinstance(path, str) or not path or type(size) is not int or size <= 0:
            return {"reason": "极音乐未返回有效路径或大小"}
        if identity and digest(path, str(size)) != identity:
            return {"reason": "极音乐当前路径或大小与资料库记录不一致，请复核曲目身份"}
        if not self.root:
            return {"reason": "未挂载原曲目录"}
        if any(x in path for x in ("://", "?", "=", "\\", "\x00")) or any(
            p in ("", ".", "..") for p in path.removeprefix("/").split("/")
        ):
            return {"reason": "上游路径格式异常"}
        if Path(path).suffix.lower() not in copy_tags.FORMATS:
            return {"reason": "不支持的文件格式"}
        for prefix, label in self.rules:
            head = prefix.rstrip("/") + "/" if prefix else ""
            if path[: len(head)].casefold() != head.casefold() or (
                not prefix and path.startswith("/")
            ):
                continue
            rel = path[len(head) :]
            hits = self.by_name.get(rel.casefold(), [])
            if len(hits) > 1:
                return {"reason": "NAS 存在多个同名文件，需人工复核"}
            file = hits[0] if hits else None
            if prefix == "/" and not file:
                return {"reason": "上游路径未命中已启用映射，请核对来源根目录"}
            info = {"origin": label, "relative": rel, "expected": size}
            if not file:
                return {
                    **info,
                    "reason": "扫描目录中没有此相对路径，请核对文件名、层级或访问权限",
                }
            try:
                if stamp(file.path, self.root) != file.stamp:
                    return {**info, "reason": "文件已变化，请重新扫描"}
            except (OSError, ValueError, RuntimeError):
                return {**info, "reason": "文件已移除或无法读取"}
            return {
                **info,
                "actual": file.stamp[2],
                "reason": "文件大小不一致"
                if file.stamp[2] != size
                else "路径与大小一致，请检查身份冲突或标签读取状态",
            }
        return {"reason": "未命中来源映射"}
