"""单曲同步。先完整暂存音频和歌词，再切换，最终登记后才允许清理临时旧版。"""

import asyncio
import json
import os
import secrets
import sqlite3
from contextlib import closing
from pathlib import PurePosixPath

import httpx

from . import cloud, drive_check, drive_resume, original_store, write_guard
from .drive_check import require
from .drive_recovery import directory, discard, lookup, reverse, transfer
from .settings import Failure, sync_enabled
from .storage import digest

UA = "ZMusic302/0.4.41"


def preview(plan, remote, values):
    """按音频、歌词列出切换与备份意图。"""
    lines = []
    for k, label in (("audio", "音频"), ("lrc", "歌词")):
        old = remote[k]
        if not plan["current"][k] and not (k == "lrc" and "lyrics" in values):
            continue
        if not old:
            action = "缺失补传"
        elif old["sha"] == plan["current"][k] and (
            not values or k == "lrc" and "lyrics" not in values
        ):
            action = "一致，跳过"
        elif k in (plan["record"] or {}).get("synced", {}):
            action = "临时改名切换"
        else:
            action = "首次移动备份后切换"
        lines.append(label + " · " + action)
    return " / ".join(lines)


async def _upload(client, path, parent, file, size):
    obj = await cloud._json(
        client,
        "POST",
        "https://uplb.115.com/3.0/sampleinitupload.php",
        data={"filename": path.name, "filesize": size, "target": f"U_1_{parent}"},
    )
    host = obj["host"]
    if host.startswith("http://"):
        host = "https://" + host[7:]
    require(cloud.hostname(host).endswith(".aliyuncs.com"), "上传主机异常")
    data = {
        "name": path.name,
        "key": obj["object"],
        "policy": obj["policy"],
        "OSSAccessKeyId": obj["accessid"],
        "success_action_status": "200",
        "callback": obj["callback"],
        "signature": obj["signature"],
    }
    async with httpx.AsyncClient(trust_env=False, timeout=120) as uploader:
        with file.open("rb") as stream:
            require(
                os.path.samestat(os.fstat(stream.fileno()), file.lstat())
                and file.resolve() == file
                and os.fstat(stream.fileno()).st_nlink == 1
                and os.fstat(stream.fileno()).st_size == size,
                "上传来源变化",
            )
            response = await uploader.post(
                host,
                data=data,
                files={"file": (path.name, stream, "application/octet-stream")},
            )
        write_guard.check(response, "115 上传")
        response.raise_for_status()
        reply = response.json()
        require(reply.get("state") is not False, "115 上传未确认")
        result = reply.get("data") or reply
        return result.get("file_id") or result.get("fid")


async def _play(client, uid, cfg, path, item, file):
    size = item["size"]
    link = await cloud._sign(
        client,
        {"fid": item["id"], "pc": item["pc"], "n": path.name, "s": size},
        size,
        uid,
    )
    await cloud.validate(link, cfg.playback.cdn_hosts)
    start = min(4096, size // 2)
    end = min(start + 4096, size) - 1
    expected = None
    if file is not None:
        with file.open("rb") as f:
            f.seek(start)
            expected = f.read(end - start + 1)
    async with (
        httpx.AsyncClient(trust_env=False, timeout=20) as reader,
        reader.stream(
            "GET",
            link,
            headers={
                "User-Agent": UA,
                "Range": f"bytes={start}-{end}",
                "Accept-Encoding": "identity",
            },
        ) as r,
    ):
        write_guard.check(r, "115 分段验证")
        require(
            r.status_code == 206
            and r.headers.get("content-range") == f"bytes {start}-{end}/{size}",
            "115 分段响应异常",
        )
        body = bytearray()
        async for chunk in r.aiter_raw():
            body.extend(chunk)
            require(len(body) <= end - start + 1, "分段过长")
        require(
            len(body) == end - start + 1 and (expected is None or body == expected),
            "115 分段内容异常",
        )


def _invalidate(rt, path):
    store = getattr(rt, "store", None)
    if store:
        with closing(sqlite3.connect(store.path, timeout=2)) as db, db:
            db.execute("DELETE FROM files WHERE path=? COLLATE NOCASE", (str(path),))


class _Task:
    def __init__(self, rt, db, key, source, backup, plan):
        self.rt, self.cfg, self.db, self.key = rt, rt.cfg, db, key
        self.source, self.backup = source, backup
        self.state = json.loads(
            db.execute("SELECT state FROM originals WHERE key=?", (key,)).fetchone()[0]
        )
        self.plan_size = plan["sizes"]["audio"]
        if plan["action"] != "clean":
            self.state["activeTask"] = plan.get("task")
        self.restoring = plan.get("cloudRestore", False)
        self.target = dict(self.state["current"])
        self.old = self.state["cloud"]
        require(
            self.old == plan["cloud"]
            and self.state["relative"].casefold() == plan["relative"].casefold(),
            "登记状态变化",
        )
        self.files = original_store._paths(source)
        self.paths = {
            k: PurePosixPath(plan["remote"], plan["relative"]).with_suffix(p.suffix)
            for k, p in self.files.items()
        }
        self.saved = {
            k: PurePosixPath("/music_bak", plan["backup"]).with_suffix(p.suffix)
            for k, p in self.files.items()
        }
        for k, name in self.state.get("cloudNames", {}).items():
            require(
                k in self.paths and name.casefold() == self.paths[k].name.casefold(),
                "115 登记名称变化",
            )
            self.paths[k] = self.paths[k].with_name(name)
        self.staged = self.state.setdefault("staged", {})
        self.backups = dict(self.state.get("backups", {}))
        self.synced = dict(self.state.get("synced", {}))
        self.steps = []
        self.cleanup = []
        self.phase = "准备"

    def log(self, status):
        self.phase = status
        if write_guard.current():
            write_guard.current().phase = status
        self.state["status"] = "NAS 已核验 · " + status
        evidence = {
            "steps": [
                [str(a), str(b), item, parent] for a, b, item, parent in self.steps
            ],
            "staged": self.staged,
            "backups": self.backups,
            "cloud": self.state["cloud"],
        }
        with self.db:
            original_store._save(self.db, self.key, self.state)
            self.db.execute(
                "INSERT INTO operations(key,action,status,evidence) VALUES(?,?,?,?)",
                (self.key, "sync", status, json.dumps(evidence)),
            )

    def local(self):
        require(
            self.cfg is self.rt.cfg
            and original_store.pair(self.source) == self.state["current"]
            and (
                self.state.get("nasCleared")
                or original_store.pair(self.backup) == self.state["first"]
            ),
            "NAS 或配置在同步中变化",
        )

    async def verify(self, remote, backups, cache=None):
        if cache is None:
            cache = {}
        for k, path in self.paths.items():
            require(
                await drive_check._lookup(self.client, cache, str(path), remote[k])
                == remote[k]
                and await drive_check._lookup(
                    self.client, cache, str(self.saved[k]), backups.get(k)
                )
                == backups.get(k),
                "115 原件或备份变化",
            )

            if remote[k] and not self.steps and not self.state.get("switching"):
                name = cache["spelling", str(path)]
                self.paths[k] = path.with_name(name)
                self.state.setdefault("cloudNames", {})[k] = name
        if self.state["current"]["lrc"]:
            drive_check.check_lyrics(cache, self.paths["audio"])
        return cache

    async def stage(self, k, cache=None):
        path, file = self.paths[k], self.files[k]
        grouped = cache is not None
        if cache is None:
            cache = {}
        parent = await directory(self.client, path.parent, True, cache=cache)
        size = file.stat().st_size
        retry = k in self.staged
        entry = self.staged.setdefault(
            k, {"name": "z302-new-" + secrets.token_hex(16) + file.suffix}
        )
        temp = path.with_name(entry["name"])
        item = await drive_check._lookup(self.client, cache, str(temp), entry)
        require(retry or not item, "临时名意外占用")
        if not item:
            require(not entry.get("id"), "已登记的临时文件消失")
            self.log("115 上传中 · " + k)
            entry["id"] = await _upload(self.client, temp, parent, file, size)
            self.log("115 上传回读 · " + k)
            if not grouped:
                await asyncio.sleep(0.7)
                item = await lookup(self.client, temp, entry)
        if grouped:
            return temp, parent, size
        return self.confirm_stage(k, temp, parent, size, item)

    def confirm_stage(self, k, temp, parent, size, item):
        """核实云端暂存对象后持久登记，批量和单曲使用相同规则。"""
        entry = self.staged[k]
        require(
            item
            and item["parent"] == parent
            and item["size"] == size
            and item["sha"] == self.target[k]
            and (not entry.get("id") or item["id"] == str(entry["id"]))
            and entry.get("item", item) == item,
            "115 临时文件校验失败",
        )
        entry.update(id=item["id"], item=item)
        self.log("115 已校验 · " + k)
        return temp, item

    def intent(self, src, dst, item, parent):
        """切换请求发出前逐曲落盘，保留中断复核所需证据。"""
        self.steps.append((src, dst, item, parent))
        self.state["switching"] = True
        self.log("115 切换中 · " + dst.name)

    async def switch(self, src, dst, item, parent):
        self.intent(src, dst, item, parent)
        return await transfer(self.client, src, dst, item, parent)

    async def apply(self, uid):
        self.local()
        new = dict(self.old)
        if self.state.get("switching"):
            new = await drive_resume.reconcile(self)
            self.state["switching"] = bool(self.steps)
        else:
            await self.verify(self.old, self.backups)
        pending = {}
        for k, sha in self.target.items():
            if sha != (new[k] or {}).get("sha"):
                require(sha, "禁止自动删除云端歌词")
                pending[k] = await self.stage(k)
        self.local()
        for k, (temp, item) in pending.items():
            path = self.paths[k]
            old = new[k]
            cache = await self.verify(new, self.backups)
            require(
                await drive_check._lookup(self.client, cache, str(temp), item) == item,
                "临时文件变化",
            )
            self.local()
            if old:
                if not self.restoring and (
                    k not in self.synced or k in self.state.get("renew", [])
                ):
                    saved = self.saved[k]
                    parent = await directory(
                        self.client, saved.parent, True, cache=cache
                    )
                    self.backups[k] = await self.switch(path, saved, old, parent)
                else:
                    name = path.with_name(
                        "z302-old-" + secrets.token_hex(16) + path.suffix
                    )
                    self.cleanup.append(
                        (name, await self.switch(path, name, old, old["parent"]))
                    )
            new[k] = await self.switch(temp, path, item, item["parent"])
            self.synced[k] = item["sha"]
        await self.verify(new, self.backups)
        self.local()
        await self.play(uid, new, pending)
        await self.verify(new, self.backups)
        self.commit(new)

    async def play(self, uid, new, pending):
        """使用本曲正式文件的直链执行分段比对。"""
        self.log("115 播放核验中")
        _invalidate(self.rt, self.paths["audio"])
        await _play(
            self.client,
            uid,
            self.cfg,
            self.paths["audio"],
            new["audio"],
            self.files["audio"] if "audio" in pending or not self.restoring else None,
        )

    def commit(self, new):
        """确认本地未变化后提交单曲同步记录。"""
        self.local()
        prior = self.state
        self.state = {
            **prior,
            "cloud": new,
            "restorePending": False,
            "renew": [k for k in prior.get("renew", []) if k not in self.backups],
            "previousSizes": sorted(
                set(prior.get("previousSizes", []))
                | {
                    self.plan_size,
                    (self.old["audio"] or {}).get("size", self.plan_size),
                }
            ),
            "synced": self.synced,
            "backups": self.backups,
            "staged": {},
            "switching": False,
        }
        try:
            self.log("115 已恢复" if self.restoring else "双端已同步")
        except Exception:
            self.state = prior
            raise

    async def execute(self):
        async with httpx.AsyncClient(trust_env=False, timeout=15) as auth:
            cookie, uid = await cloud._authorize(auth, self.cfg.tgtodrive)
        require(digest(uid) == self.old["account"], "115 账号变化")
        async with httpx.AsyncClient(
            trust_env=False, timeout=20, headers={"Cookie": cookie, "User-Agent": UA}
        ) as self.client:
            try:
                await self.apply(uid)
            except Exception as exc:  # noqa: BLE001 - 单曲边界保留现场，禁止未处理异常触发重发
                reason = exc.code if isinstance(exc, Failure) else type(exc).__name__
                guard = write_guard.current()
                if guard and not guard.reason and isinstance(exc, httpx.TransportError):
                    guard.reason = self.phase + " · 网络异常"
                if self.state.get("switching") and not self.steps:
                    return "中断复核 · " + reason
                status = (
                    guard.reason
                    if guard and guard.reason
                    else self.phase + " · " + reason
                )
                if self.steps and guard and guard.reason:
                    status += " · 切换待复核"
                    _invalidate(self.rt, self.paths["audio"])
                elif self.steps:
                    try:
                        await reverse(self.client, self.steps)
                        await self.verify(self.old, self.state.get("backups", {}))
                        self.state["switching"] = False
                        status += " · 已回退"
                    except Exception:  # noqa: BLE001 - 补偿或清理异常必须保留任务记录
                        if guard and guard.reason:
                            status += " · 回退待复核 · " + guard.reason
                        else:
                            status += " · 回退冲突，人工复核"
                    finally:
                        _invalidate(self.rt, self.paths["audio"])
                    if not self.state["switching"] and self.old["audio"]:
                        try:
                            await _play(
                                self.client,
                                uid,
                                self.cfg,
                                self.paths["audio"],
                                self.old["audio"],
                                None,
                            )
                        except (
                            Failure,
                            httpx.HTTPError,
                            OSError,
                            ValueError,
                            KeyError,
                        ):
                            status += " · 旧版播放待核验"
                if not self.state.get("switching"):
                    status += " · 115 待重试"
            else:
                status = (
                    "115 已恢复" if self.restoring else "双端已同步"
                ) + " · 分段验证通过"
                for name, item in self.cleanup:
                    try:
                        await self.verify(self.state["cloud"], self.backups)
                        await discard(self.client, name, item)
                    except Exception:  # noqa: BLE001 - 补偿或清理异常必须保留任务记录
                        status += " · 临时旧版待清理 " + name.name
            self.log(status)
            return status


def run(rt, path, key, source, backup, plan):
    """NAS 已提交后独立执行，云端失败不回写 NAS。"""
    try:
        require(not path.is_symlink() and path.is_file(), "登记库异常")
        with closing(sqlite3.connect(path, timeout=2)) as db:
            task = _Task(rt, db, key, source, backup, plan)
            require(sync_enabled(task.cfg), "115 同步已关闭，NAS 已完成，云端待重试")
            if not task.state.get("switching"):
                task.log("115 待同步")
            try:
                return asyncio.run(task.execute())
            except (Failure, httpx.HTTPError, ValueError, OSError, KeyError) as exc:
                status = "115 状态待复核 · " + (
                    exc.code if isinstance(exc, Failure) else type(exc).__name__
                )
                if not task.state.get("switching"):
                    task.log(status)
                return status
    except Exception as exc:  # noqa: BLE001 - 单曲边界保留现场，禁止未处理异常触发重发
        return "115 状态待复核 · " + (
            exc.code if isinstance(exc, Failure) else type(exc).__name__
        )
