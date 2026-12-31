"""仅凭本任务的已登记对象和完整目录快照识别中断点。"""

import json
import re
from pathlib import PurePosixPath

from .drive_check import _lookup, require


async def reconcile(task, cache=None):
    """只读匹配日志前缀；未找到唯一状态时禁止任何云端操作。"""
    row = task.db.execute(
        "SELECT evidence FROM operations WHERE key=? AND action='sync' ORDER BY id DESC LIMIT 1",
        (task.key,),
    ).fetchone()
    require(row, "切换日志缺失")
    evidence = json.loads(row[0])
    require(
        evidence["cloud"] == task.old
        and evidence["staged"] == task.staged
        and evidence["steps"],
        "切换日志与登记不符",
    )
    initial = {}
    allowed = {}
    for k, path in task.paths.items():
        old = task.old[k]
        initial[path] = old
        initial[task.saved[k]] = task.backups.get(k)
        if task.target[k] == (old or {}).get("sha"):
            continue
        entry = task.staged.get(k, {})
        item = entry.get("item")
        require(
            item
            and item["sha"] == task.target[k]
            and item["id"] == entry["id"]
            and item["size"] == task.files[k].stat().st_size
            and re.fullmatch(
                "z302-new-[a-f0-9]{32}" + re.escape(path.suffix),
                entry["name"],
                re.IGNORECASE | re.ASCII,
            ),
            "临时文件登记不完整",
        )
        temp = path.with_name(entry["name"])
        initial[temp] = item
        allowed[temp] = (k, path)
        if old:
            backup = k not in task.synced or k in task.state.get("renew", [])
            allowed[path] = (k, task.saved[k] if backup else None)

    steps = []
    for src, dst, item, parent in evidence["steps"]:
        src, dst = PurePosixPath(src), PurePosixPath(dst)
        require(src in allowed and initial[src] == item, "切换来源不符")
        k, expected = allowed.pop(src)
        if expected is None:
            require(
                dst.parent == src.parent
                and parent == item["parent"]
                and re.fullmatch(
                    "z302-old-[a-f0-9]{32}" + re.escape(src.suffix),
                    dst.name,
                    re.IGNORECASE | re.ASCII,
                ),
                "旧版临时路径异常",
            )
            initial[dst] = None
        else:
            require(dst == expected, "切换目标不符")
        steps.append((src, dst, item, parent))

    if cache is None:
        cache = {}
    actual = {p: await _lookup(task.client, cache, str(p)) for p in initial}
    model = initial.copy()
    matches = [0] if actual == model else []
    for index, (src, dst, item, parent) in enumerate(steps, 1):
        require(model[src] == item and model[dst] is None, "切换顺序不符")
        model[src] = None
        model[dst] = {**item, "parent": parent}
        if model == actual:
            matches.append(index)
    require(len(matches) == 1, "云端文件身份、摘要或位置变化，请人工复核")
    new = dict(task.old)
    completed = steps[: matches[0]]
    for src, dst, item, parent in completed:
        for k, path in task.paths.items():
            if src == path:
                new[k] = None
                if dst == task.saved[k]:
                    task.backups[k] = actual[dst]
                else:
                    task.cleanup.append((dst, actual[dst]))
            elif dst == path:
                new[k] = actual[path]
                task.synced[k] = item["sha"]
    await task.verify(new, task.backups, cache)
    task.local()
    task.steps = completed
    return new
