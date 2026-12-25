"""在构建机生成无声容器；镜像内只读验证实际 fpcalc 管道。"""

import asyncio
import io
import os
import subprocess
import sys
import time
from pathlib import Path


def encode(folder):
    """为解码测试生成无声、无版权内容的格式样本。"""
    folder.mkdir(exist_ok=True)
    for ext, codec in (("mp3", "libmp3lame"), ("flac", "flac"), ("m4a", "aac")):
        subprocess.run(
            [
                os.environ.get("FFMPEG", "ffmpeg"),
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=44100:cl=stereo",
                "-t",
                "180" if ext == "mp3" else "1200",
                "-c:a",
                codec,
                *(["-movflags", "+faststart"] if ext == "m4a" else []),
                str(folder / f"silent.{ext}"),
            ],
            check=True,
            timeout=40,
        )


async def verify(folder):
    """通过服务的分段读取及解码入口，断言未读完整文件。"""
    from zmusic import fingerprint, tags

    for ext in ("mp3", "flac", "m4a"):
        data = (folder / f"silent.{ext}").read_bytes()
        stream = tags.Ranges(
            None, io.BytesIO(data), len(data), [0], time.monotonic() + 15
        )
        async with asyncio.timeout(20):
            value = await fingerprint.calculate(stream, ext, 15)
        assert value and 0 < stream.meter[0] < len(data)
        print(ext, len(data), stream.meter[0], "OK")


if __name__ == "__main__":
    folder = Path(sys.argv[2])
    if sys.argv[1] == "encode":
        encode(folder)
    else:
        asyncio.run(verify(folder))
