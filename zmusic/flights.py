"""只合并同一事件循环中尚未完成的取链请求。"""

import asyncio
import time
from dataclasses import dataclass


@dataclass
class _Flight:
    task: asyncio.Task
    waiters: int = 0


def _consume(task):
    # 最后一个等待者取消时，任务也可能刚好抛出异常。
    if not task.cancelled():
        task.exception()


class Flights:
    """按网关实例隔离共享任务，不缓存已完成的直链。"""

    def __init__(self):
        self._active = {}

    async def run(self, key, factory, trace):
        """每个等待者独立超时，最后一个离开时取消未完成的工作。"""
        flight = self._active.get(key)
        joined = flight is not None and not flight.task.done()
        if not joined:
            flight = _Flight(asyncio.create_task(factory()))
            flight.task.add_done_callback(_consume)
            self._active[key] = flight
        flight.waiters += 1
        trace["joined"] = joined
        start = time.monotonic()
        try:
            return await asyncio.shield(flight.task)
        finally:
            if joined:
                trace["stages"]["join"] = round((time.monotonic() - start) * 1000)
            flight.waiters -= 1
            if not flight.waiters:
                if self._active.get(key) is flight:
                    del self._active[key]
                if not flight.task.done():
                    flight.task.cancel()
