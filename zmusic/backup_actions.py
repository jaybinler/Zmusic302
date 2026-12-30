"""仅处理已登记的首份备份，禁止由请求直接指定路径或对象 ID。"""

import asyncio
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import httpx

from . import cloud, drive_recovery, drive_sync, original_store
from .drive_check import require
from .drive_recovery import lookup
from .settings import sync_enabled
from .storage import digest


def _record(db, key, state, status):
    state["status"] = status
    with db:
        original_store._save(db, key, state)
        db.execute(
            "INSERT INTO operations(key,action,status,evidence) VALUES(?,?,?,?)",
            (key, "clean", status, json.dumps(state)),
        )


async def _remove_remote(task, db, state):
    cfg = task.cfg
    async with httpx.AsyncClient(trust_env=False, timeout=15) as auth:
        cookie, uid = await cloud._authorize(auth, cfg.tgtodrive)
    require(digest(uid) == task.old["account"], "115 账号变化")
    async with httpx.AsyncClient(
        headers={"Cookie": cookie}, trust_env=False, timeout=15
    ) as task.client:
        for kind in list(state["backups"]):
            task.local()
            await task.verify(task.old, state["backups"])
            item = state["backups"][kind]
            path = task.saved[kind]
            require(
                path.parts[1] == "music_bak"
                and item["id"]
                not in [(task.old[k] or {}).get("id") for k in ("audio", "lrc")],
                "禁止删除正式文件",
            )
            _record(db, task.key, state, "待清理 115 备份 · " + kind)
            await drive_recovery._post(
                task.client, "rb/delete", {"pid": item["parent"], "fid[0]": item["id"]}
            )
            require(await lookup(task.client, path) is None, "115 清理未确认，请复核")
            del state["backups"][kind]
            state.setdefault("renew", []).append(kind)
            _record(db, task.key, state, "已清理 115 备份 · " + kind)


def clean(rt, path, key, source, backup, plan, target):
    """执行已二次确认的清理，每项单独回读和登记。"""
    require(path.is_file() and not path.is_symlink(), "登记库异常")
    with closing(sqlite3.connect(path, timeout=2)) as db:
        task = drive_sync._Task(rt, db, key, source, backup, plan)
        state = task.state
        require(
            {**plan["record"], "staged": {}} == state and not state["staged"],
            "备份登记变化",
        )
        task.local()
        if target != "nas":
            require(
                sync_enabled(rt.cfg) and state.get("backups"),
                "无可清理的 115 备份或同步未开启",
            )
            asyncio.run(_remove_remote(task, db, state))
        if target != "cloud":
            require(not state.get("nasCleared"), "NAS 备份已清理")
            task.local()
            for kind, file in original_store._paths(backup).items():
                if state["first"][kind]:
                    require(
                        original_store._hash(file) == state["first"][kind]
                        and file != source,
                        "备份变化",
                    )
                    _record(db, key, state, "待清理 NAS 备份 · " + kind)
                    file.unlink()
                    require(not file.exists(), "清理未完成")
            state["nasCleared"] = True
        label = {"nas": "NAS", "cloud": "115", "both": "双端"}[target] + "备份已清理"
        _record(db, key, state, label)
        return label


class _Restore(drive_sync._Task):
    async def apply(self, uid):
        self.local()
        await self.verify(self.old, self.backups)
        require(self.backups and self.old["audio"], "无可恢复的云端备份")
        self.target = {k: (self.old[k] or {}).get("sha") for k in self.files}
        with tempfile.TemporaryDirectory(
            prefix=".z302-", dir=self.source.parent
        ) as folder:
            for kind, item in self.backups.items():
                self.target[kind] = item["sha"]
                if self.target[kind] == (self.old[kind] or {}).get("sha"):
                    continue
                local = original_store._paths(self.backup)[kind]
                if (
                    not self.state.get("nasCleared")
                    and original_store._hash(local) == item["sha"]
                ):
                    self.files[kind] = local
                else:
                    out = Path(folder) / self.saved[kind].name
                    await self._download(uid, kind, item, out)
                    self.files[kind] = out
            await super().apply(uid)

    async def _download(self, uid, kind, item, out):
        from .copy_check import ensure_space

        ensure_space(out.parent, item["size"])
        url = await cloud._sign(
            self.client,
            {
                "fid": item["id"],
                "pc": item["pc"],
                "s": item["size"],
                "n": self.saved[kind].name,
            },
            item["size"],
            uid,
        )
        await cloud.validate(url, self.cfg.playback.cdn_hosts)
        async with (
            httpx.AsyncClient(timeout=60, trust_env=False) as reader,
            reader.stream(
                "GET",
                url,
                headers={"User-Agent": drive_sync.UA, "Accept-Encoding": "identity"},
            ) as response,
        ):
            require(response.status_code == 200, "读取 115 首份备份失败")
            with out.open("xb") as stream:
                async for block in response.aiter_raw():
                    require(stream.tell() + len(block) <= item["size"], "云端备份过大")
                    stream.write(block)
        require(
            out.stat().st_size == item["size"]
            and original_store._hash(out) == item["sha"],
            "云端备份校验失败",
        )


def restore(rt, path, key, source, backup, plan):
    """使用首份副本恢复 115；保留云端首份与 NAS 当前版本。"""
    require(
        sync_enabled(rt.cfg) and path.is_file() and not path.is_symlink(),
        "请检查同步开关和登记库",
    )
    with closing(sqlite3.connect(path, timeout=2)) as db:
        task = _Restore(rt, db, key, source, backup, {**plan, "cloudRestore": True})
        require(
            task.backups and (not task.staged or task.state.get("restorePending")),
            "没有可恢复的云端备份",
        )
        task.state["restorePending"] = True
        task.log("115 恢复待执行")
        return asyncio.run(task.execute())
