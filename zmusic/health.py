"""来源级退避和失败探测，过期时间在重启后仍可用。"""

import time
from email.utils import parsedate_to_datetime


def retry_after(value):
    """解析秒数及 HTTP 日期，非法格式采用本地退避。"""
    try:
        seconds = (
            int(value)
            if value.isdecimal()
            else parsedate_to_datetime(value).timestamp() - time.time()
        )
        return min(86400, max(0, int(seconds) + 1))
    except (ValueError, TypeError, OverflowError, OSError, AttributeError):
        return 0


def read(db, src):
    """返回此来源剩余的冷却秒数。"""
    row = db.execute(
        "SELECT until FROM source_health WHERE source=?", (src,)
    ).fetchone()
    return max(0, row[0] - time.time()) if row else 0


def record(db, src, seconds, code):
    """不保存 URL 或响应正文。"""
    db.execute(
        "INSERT OR REPLACE INTO source_health VALUES(?,?,?)",
        (src, int(time.time() + seconds + 1), code),
    )


def stop(db, bid):
    """首条真实待办探测失败时结束该组，未运行的歌曲保留上次有效待办。"""
    db.execute(
        """UPDATE batch_items SET state='跳过',reason='来源未恢复，未发起请求' WHERE batch=? AND state='待执行' AND EXISTS(SELECT 1 FROM batches WHERE id=? AND state='运行中')""",
        (bid, bid),
    )
    db.execute(
        "UPDATE batches SET state='完成',ended=unixepoch(),reason='来源未恢复，已停止本轮重试' WHERE id=? AND state='运行中'",
        (bid,),
    )
