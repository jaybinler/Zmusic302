"""独立 Python 子进程入口。仅加载一个平台的原生库，完成一次搜索或单曲核查后退出。"""

import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone


def _body(response):
    value = response.body
    code = value.get("error_code") or value.get("code") or response.status
    if str(code) in {"152", "401", "403", "429", "20028", "-460"}:
        raise PermissionError
    if response.status != 200 or str(code) not in ("0", "200"):
        raise ValueError
    return value


def _lookup(call, *args, **kwargs):
    # 同一操作内的后续平台请求也要间隔，避免一次预览突发请求。
    time.sleep(1.05)
    return _body(call(*args, **kwargs))


def _netease_song(row):
    album = row.get("al") or row.get("album") or {}
    artists = row.get("ar") or row.get("artists") or []
    return {
        "id": row["id"],
        "title": row["name"],
        "artist": " / ".join(a["name"] for a in artists),
        "album": album.get("name"),
        "release": album.get("id"),
        "duration": round((row.get("dt") or row.get("duration") or 0) / 1000),
    }


def _netease(client, query):
    if isinstance(query, str):
        data = _body(client.search(query, limit=12))["result"]
        return [_netease_song(r) for r in data.get("songs", [])[:12]]
    if "albumSearch" in query:
        data = _body(client.search(query["albumSearch"], limit=8, type=10))["result"]
        return [dict(id=a["id"], title=a["name"]) for a in data.get("albums", [])[:8]]
    if "albumLookup" in query:
        data = _body(client.album(query["albumLookup"]))
        album = data["album"]
        artists = album.get("artists") or [album.get("artist") or {}]
        return [
            dict(
                id=album["id"],
                title=album["name"],
                _image=album.get("picUrl"),
                date=datetime.fromtimestamp(
                    album["publishTime"] / 1000, timezone(timedelta(hours=8))
                )
                .date()
                .isoformat()
                if album.get("publishTime", 0) > 0
                else "",
                albumArtist=" / ".join(a["name"] for a in artists if a.get("name")),
            ),
            *[
                dict(
                    **_netease_song(t),
                    discNumber=t.get("cd"),
                    track=t.get("no"),
                )
                for t in data.get("songs", [])[:100]
                if str((t.get("al") or {}).get("id")) == query["albumLookup"]
            ],
        ]
    item = _body(client.song_detail(query["id"]))["songs"][0]
    row = _netease_song(item)
    if str(row["id"]) != query["id"]:
        raise ValueError
    row["_image"] = item["al"].get("picUrl")
    row["track"] = item.get("no")
    row["discNumber"] = item.get("cd")
    if item.get("publishTime", 0) > 0:
        row["date"] = (
            datetime.fromtimestamp(
                item["publishTime"] / 1000, timezone(timedelta(hours=8))
            )
            .date()
            .isoformat()
        )
    if query.get("_skipLyrics"):
        return [row]
    try:
        data = _lookup(client.lyric, item["id"])
        if not data.get("nolyric") and not data.get("uncollected"):
            row["lyrics"] = (data.get("lrc") or {}).get("lyric")
    except PermissionError:
        row["lyricError"] = "source_restricted"
    except (ValueError, KeyError, TypeError):
        row["lyricError"] = "upstream_error"
    return [row]


def _kg_song(song):
    # 同一音频 hash 可能对应不同合辑，保留专辑 ID 和版本后缀。
    return {
        "id": song["FileHash"],
        "title": song["OriSongName"],
        "artist": song["SingerName"],
        "album": song.get("AlbumName"),
        "release": song.get("AlbumID"),
        "duration": song.get("Duration"),
        "edition": song.get("Suffix") or song.get("OtherName"),
    }


def _select_lyric(items, song):
    def norm(s):
        return re.sub(r"[\s·,，、/＆&]+", "", s).casefold()

    for item in items:
        if norm(item.get("song", "")) != norm(song["title"]) or norm(
            item.get("singer", "")
        ) != norm(song["artist"]):
            continue
        if (
            song.get("duration")
            and abs(float(item.get("duration") or 0) / 1000 - float(song["duration"]))
            <= 3
        ):
            return item
    return None


def _kugou(client, query):
    if isinstance(query, str):
        data = _body(client.search(query))["data"]
        return [_kg_song(r) for r in data.get("lists", [])[:12]]
    row = query.copy()
    h = row["id"]
    item = _body(client.audio(h))["data"][0]
    if str(item["hash"]).lower() != h.lower():
        raise ValueError
    if row.get("release"):
        try:
            album = _lookup(client.album_detail, row["release"])["data"][0]
            if str(album["album_id"]) == row["release"] and album[
                "album_name"
            ] == row.get("album"):
                row["_image"] = album.get("sizable_cover", "").replace("{size}", "500")
                row["albumArtist"] = album.get("author_name")
                row["date"] = album.get("publish_date")
                if "合辑" in str(album.get("type", "")):
                    row["edition"] = "合辑"
            else:
                row["coverError"] = "selection_changed"
        except PermissionError:
            row["coverError"] = "source_restricted"
        except (ValueError, KeyError, TypeError, IndexError):
            row["coverError"] = "upstream_error"
    if query.get("_skipLyrics"):
        return [row]
    try:
        data = _lookup(client.search_lyric, row["title"] + " " + row["artist"], h)
        candidates = data.get("candidates", [])
        candidate = _select_lyric(candidates, row)
        if candidate:
            encoded = _lookup(
                client.lyric, candidate["id"], candidate["accesskey"], fmt="lrc"
            )["content"]
            row["lyrics"] = base64.b64decode(encoded).decode("utf-8-sig")
        elif candidates:
            row["lyricError"] = "lyric_mismatch"
    except PermissionError:
        row["lyricError"] = "source_restricted"
    except (ValueError, KeyError, TypeError, IndexError):
        row["lyricError"] = "upstream_error"
    return [row]


def _dispatch(source, query):
    if source == "kugou":
        from MusicLibrary.kuGouMusicApi import KuGouMusicApi

        client, fetch = KuGouMusicApi(), _kugou
    elif source == "netease":
        from MusicLibrary.neteaseCloudMusicApi import NeteaseCloudMusicApi

        client, fetch = NeteaseCloudMusicApi(), _netease
    else:
        raise ValueError
    return [] if query is None else fetch(client, query)


def _main():
    # C 运行库会直接向 stdout 打印请求参数，仅专用描述符允许输出结构化结果。
    out = os.dup(1)
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    try:
        source, query = json.loads(sys.stdin.buffer.read(16384))
        result = {"rows": _dispatch(source, query)}
    except PermissionError:
        result = {"error": "source_restricted"}
    except (ImportError, OSError, RuntimeError):
        result = {"error": "worker_failed"}
    except Exception:  # noqa: BLE001 — 第三方异常可能含请求参数，仅返回错误分类
        result = {"error": "upstream_error"}
    with os.fdopen(out, "wb") as stream:
        stream.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    _main()
