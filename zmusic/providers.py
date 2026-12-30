"""只向固定音乐服务提交检索词。响应大小、重定向及连接时间均设上限。"""

import asyncio
import base64
import hashlib
import hmac
import io
import json
import re
import time
from pathlib import Path

import httpx
from PIL import Image

from . import domestic
from .companions import image_ok
from .settings import Failure

SOURCES = {
    **domestic.SOURCES,
    "mb": ("MusicBrainz", "录音、发行版本、日期、曲序"),
    "caa": ("Cover Art Archive", "指定发行版正面封面，需同时启用 MusicBrainz 搜索"),
    "lrc": ("LRCLIB", "同步及纯文本歌词、曲名、歌手、专辑"),
    "tencent": ("腾讯云音速达", "授权曲库检索、歌手、专辑、时长"),
}
KEY_FILE = Path("/run/secrets/yinsuda.json")
UA = "ZMusic302/0.4.34.2 ( https://github.com/jaybinler/Zmusic302 )"
UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
LIMIT = 2 * 1024**2


def _tencent(query):
    """按腾讯云 TC3 标准签署只读搜索请求，凭据不进入返回数据。"""
    try:
        key = json.loads(KEY_FILE.read_text(encoding="utf8"))
        sid, secret, app, user = (
            key[k] for k in ("SecretId", "SecretKey", "AppName", "UserId")
        )
        if (
            not all(isinstance(v, str) and v.strip() for v in (sid, secret, app, user))
            or not sid.isalnum()
        ):
            raise ValueError
    except (ValueError, OSError, TypeError, KeyError):
        raise Failure(403, "source_credentials") from None
    now = int(time.time())
    date = time.strftime("%Y-%m-%d", time.gmtime(now))
    host = "yinsuda.tencentcloudapi.com"
    body = json.dumps(
        {"AppName": app, "UserId": user, "KeyWord": query, "Limit": 10}
    ).encode()
    canonical = f"POST\n/\n\ncontent-type:application/json\nhost:{host}\n\ncontent-type;host\n{hashlib.sha256(body).hexdigest()}"
    scope = date + "/yinsuda/tc3_request"
    message = f"TC3-HMAC-SHA256\n{now}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    signing = ("TC3" + secret).encode()
    for part in (date, "yinsuda", "tc3_request", message):
        signing = hmac.digest(signing, part.encode(), "sha256")
    return "https://" + host + "/", {
        "content": body,
        "headers": {
            "Content-Type": "application/json",
            "X-TC-Timestamp": str(now),
            "X-TC-Action": "SearchKTVMusics",
            "X-TC-Version": "2022-05-27",
            "Authorization": f"TC3-HMAC-SHA256 Credential={sid}/{scope}, SignedHeaders=content-type;host, Signature={signing.hex()}",
        },
    }


def _credits(row):
    return "".join(
        (c.get("name") or c["artist"]["name"]) + c.get("joinphrase", "")
        for c in row.get("artist-credit", [])
    ).strip()


def _records(src, data):
    if src == "mb":
        for r in data["recordings"]:
            for release in (r.get("releases") or [{}])[:5]:
                for medium in (release.get("media") or [{}])[:4]:
                    for track in (medium.get("track") or medium.get("tracks") or [{}])[
                        :3
                    ]:
                        if track.get("recording", {}).get("id", r["id"]) != r["id"]:
                            continue
                        date = release.get("date", "")
                        yield {
                            "id": r["id"],
                            "release": release.get("id", ""),
                            "title": track.get("title") or r["title"],
                            "artist": _credits(track) or _credits(r),
                            "album": release.get("title"),
                            "albumArtist": _credits(release),
                            "date": date,
                            "year": date[:4],
                            "duration": round(
                                (track.get("length") or r.get("length") or 0) / 1000
                            ),
                            "discNumber": medium.get("position"),
                            "track": track.get("number"),
                            "country": release.get("country"),
                            "edition": " ".join(
                                filter(
                                    None,
                                    [
                                        r.get("disambiguation"),
                                        release.get("disambiguation"),
                                    ],
                                )
                            ),
                        }
    elif src == "lrc":
        for r in data:
            yield {
                "id": r["id"],
                "title": r["trackName"],
                "artist": r["artistName"],
                "album": r.get("albumName"),
                "duration": round(r.get("duration") or 0),
                "lyrics": r.get("syncedLyrics") or r.get("plainLyrics"),
                "synced": bool(r.get("syncedLyrics")),
                "instrumental": r.get("instrumental") is True,
            }
    else:
        response = data["Response"]
        if "Error" in response:
            code = response["Error"]["Code"]
            raise Failure(
                502,
                "source_rate"
                if "Limit" in code
                else "source_credentials"
                if "Auth" in code
                else "upstream_error",
            )
        for r in response["KTVMusicInfoSet"]:
            yield {
                "id": r["MusicId"],
                "title": r["Name"],
                "artist": " / ".join(r["SingerSet"]),
                "album": (r.get("AlbumInfo") or {}).get("Name"),
                "duration": round((r.get("Duration") or 0) / 1000),
            }


def _image(raw):
    if not image_ok(raw):
        raise Failure(422, "invalid_cover")
    with Image.open(io.BytesIO(raw)) as im:
        return {
            "coverPixels": im.convert("RGB")
            .resize((16, 16), Image.Resampling.LANCZOS)
            .tobytes()
            .hex(),
            "coverArea": im.width * im.height,
            **(
                {"coverError": "invalid_cover"}
                if min(im.size) < 80 or max(im.size) > 2 * min(im.size)
                else {}
            ),
            "coverArt": "data:image/"
            + im.format.lower()
            + ";base64,"
            + base64.b64encode(raw).decode(),
            "image": f"{im.width} × {im.height} · {im.format} · {len(raw)} B",
        }


async def fetch(src, query, timeout):
    """取回已启用来源的有限候选或封面，错误只公开分类。"""
    if src in domestic.SOURCES:
        return await domestic.fetch(src, query, timeout)
    try:
        options = {}
        if src == "caa":
            if not re.fullmatch(UUID, query):
                raise Failure(400, "invalid_input")
            url = f"https://coverartarchive.org/release/{query}/front-500"
        elif src == "tencent":
            url, options = await asyncio.to_thread(_tencent, query)
        elif src == "mb":
            url = "https://musicbrainz.org/ws/2/recording"
            if isinstance(query, dict):
                from .identifiers import expression as id_query

                expression = id_query(query)
            elif isinstance(query, tuple):
                title, artist = query
                expression = f'recording:"{title}" AND artist:"{artist}"'
            else:
                expression = " ".join(re.findall(r"\w+", query))
            options["params"] = {
                "query": expression,
                "fmt": "json",
                "limit": 10,
            }
        else:
            url = "https://lrclib.net/api/search"
            options["params"] = {"q": query}
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(
                trust_env=False,
                timeout=timeout,
                headers={"User-Agent": UA, "Accept-Encoding": "identity"},
            ) as client,
        ):
            for _ in range(5):
                async with client.stream(
                    "POST" if src == "tencent" else "GET", url, **options
                ) as response:
                    if src == "caa" and response.is_redirect:
                        target = response.url.join(response.headers["location"])
                        if (
                            target.scheme != "https"
                            or target.port not in (443, None)
                            or target.userinfo
                            or not re.fullmatch(
                                r"(?:[a-z0-9-]+\.)*(?:archive\.org|coverartarchive\.org)",
                                target.host,
                            )
                        ):
                            raise Failure(422, "invalid_target")
                        url = target
                        continue
                    if response.status_code == 404:
                        return []
                    if response.status_code in (429, 503):
                        from .health import retry_after

                        failure = Failure(
                            502,
                            "source_rate"
                            if response.status_code == 429
                            else "source_unavailable",
                        )
                        failure.retry_after = retry_after(
                            response.headers.get("retry-after", "")
                        )
                        raise failure
                    if response.status_code in (401, 403):
                        raise Failure(502, "source_credentials")
                    if (
                        response.status_code != 200
                        or response.headers.get("content-encoding", "identity")
                        != "identity"
                    ):
                        raise Failure(502, "upstream_error")
                    raw = bytearray()
                    async for block in response.aiter_bytes(16384):
                        if len(raw) + len(block) > LIMIT:
                            raise Failure(422, "body_limit")
                        raw.extend(block)
                    if src == "caa":
                        return [await asyncio.to_thread(_image, raw)]
                    rows = []
                    for item in _records(src, json.loads(raw)):
                        if not item.get("title") or not item.get("id"):
                            continue
                        row = {
                            k: str(v)
                            for k, v in item.items()
                            if v
                            and isinstance(v, (int, str))
                            and len(str(v)) <= (32000 if k == "lyrics" else 512)
                            and "://" not in str(v)
                        }
                        row["source"] = src
                        if "id" in row and "title" in row and row not in rows:
                            rows.append(row)
                        if len(rows) >= 30:
                            break
                    return rows
            raise Failure(502, "invalid_target")
    except (TimeoutError, httpx.TimeoutException):
        raise Failure(504, "timeout") from None
    except (
        httpx.HTTPError,
        ValueError,
        KeyError,
        IndexError,
        AttributeError,
        TypeError,
        UnicodeError,
        OverflowError,
        OSError,
        RecursionError,
    ):
        raise Failure(502, "upstream_error") from None
