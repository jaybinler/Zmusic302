#!/usr/bin/env bash
# 发布前仅使用临时文件验证默认身份、授权范围、降权及重复执行。
set -euo pipefail
image=$1
music="$2/music"
backup="$2/music_bak"
mkdir -p "$music/心电心" "$music/music_bak" "$backup"
song="$music/心电心/01.Happy Loving.mp3"
printf 'original' > "$song"
touch "$music/music_bak/old.flac" "$backup/keep.mp3" "$music/other.txt"
ln -s /music_bak/keep.mp3 "$music/link.mp3"
ln "$music/other.txt" "$music/alias.mp3"
chmod 0755 "$music" "$music/心电心"
chmod 0644 "$song"
before="$(stat -c '%u:%g:%a' "$music/music_bak/old.flac" "$backup/keep.mp3" "$music/other.txt")"
owner="$(stat -c %u "$song")"
docker run --rm --network none "$image" python -c 'import os; assert os.getuid()==os.getgid()==10001'
if docker run --rm --network none --cap-drop ALL "$image" python -c 'print("unexpected root")'; then
  echo "missing SETUID/SETGID did not stop startup" >&2
  exit 1
fi
opts=(--read-only --network none --cap-drop ALL --cap-add CHOWN --cap-add FOWNER --cap-add SETUID --cap-add SETGID
  --security-opt no-new-privileges:true -e PUID=12001 -e PGID=12002 -e ZMUSIC_AUTO_PERMISSIONS=1
  -e ZMUSIC_SOURCE_ROOT=/music-source -e ZMUSIC_WRITE_ROOT=/music-write -e ZMUSIC_BACKUP_ROOT=/music_bak
  -v "$music:/music-write:rw" -v "$music:/music-source:ro" -v "$backup:/music_bak:rw"
  -v "$PWD/config.example.yaml:/config/config.yaml:ro" --tmpfs /data:rw,uid=12001,gid=12002,mode=0700)
trap 'docker rm -f permissions-smoke || true' EXIT
for i in 1 2; do
  docker run -d --name permissions-smoke "${opts[@]}" "$image"
  ready=0
  for attempt in {1..20}; do
    if docker exec --user 12001:12002 permissions-smoke python -c '
from urllib.request import urlopen
from pathlib import Path
import os
status = dict(line.split(":",1) for line in Path("/proc/1/status").read_text().splitlines() if ":" in line)
assert status["Uid"].split()==["12001"]*4 and status["Gid"].split()==["12002"]*4
assert not status["Groups"].strip() and int(status["NoNewPrivs"])==1
assert all(int(status[k],16)==0 for k in ("CapEff","CapPrm","CapAmb","CapInh"))
assert os.access("/music-write/心电心/01.Happy Loving.mp3",os.W_OK)
assert urlopen("http://127.0.0.1:18025/healthz", timeout=2).status == 200
' 2>/dev/null; then ready=1; break; fi
    sleep 1
  done
  docker logs permissions-smoke
  test "$ready" = 1
  test "$(stat -c %u:%g:%a "$song")" = "$owner:12002:664"
  test "$(stat -c %g:%a "$music/心电心")" = "12002:775"
  test "$(cat "$song")" = original
  test "$(stat -c '%u:%g:%a' "$music/music_bak/old.flac" "$backup/keep.mp3" "$music/other.txt")" = "$before"
  docker rm -f permissions-smoke
done
trap - EXIT
