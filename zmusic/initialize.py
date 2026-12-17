"""仅由显式初始化服务调用，不遍历或修改目录内容。"""

import os
import sys
from pathlib import Path


def initialize(uid, gid):
    """只调整两个挂载根目录的属主，拒绝 root、符号链接和非挂载点。"""
    if not all(0 < n < 2**31 for n in (uid, gid)):
        raise ValueError("PUID and PGID must be positive non-root IDs")
    roots = ("/config", "/data")
    mounts = {
        line.split()[4]
        for line in Path("/proc/self/mountinfo").read_text().splitlines()
    }
    for path in roots:
        if os.path.islink(path) or path not in mounts or not os.path.isdir(path):
            raise ValueError(f"check mount: {path}")
    for path in roots:
        os.chown(path, uid, gid, follow_symlinks=False)


if __name__ == "__main__":
    try:
        initialize(int(sys.argv[1]), int(sys.argv[2]))
    except (ValueError, IndexError, OSError) as exc:
        sys.exit(f"初始化失败 {exc}，请检查挂载、PUID/PGID 和 NAS 属主设置")
