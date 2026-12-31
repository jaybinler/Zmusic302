FROM node:24-bookworm-slim AS console
WORKDIR /ui
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

# PyPI 0.0.4 的 Linux wheel 缺少 ELF 动态库，取相同接口的上游 AMD64 发布包。
FROM python:3.11-slim-bookworm AS native
ADD --checksum=sha256:87f634249b5c7eeed4a556726e1783ce8526a079e1c1f50c0a788d5b09301ddf https://github.com/2061360308/MusicLibrary/releases/download/v0.0.9/linux-x64-v0.0.9.zip /tmp/music-native.zip
RUN python -c "import zipfile; z=zipfile.ZipFile('/tmp/music-native.zip'); [z.extract('lib/lib'+n+'.so', '/native') for n in ('engine','ncm_music_api','kugou_music_api')]"

FROM python:3.11-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends libcurl4 libchromaprint-tools && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt && pip check
COPY --from=native /native/lib/ /usr/local/lib/python3.11/site-packages/MusicLibrary/lib/
RUN echo /usr/local/lib/python3.11/site-packages/MusicLibrary/lib > /etc/ld.so.conf.d/music.conf && ldconfig
ARG ZMUSIC_BUILD_COMMIT
ENV ZMUSIC_BUILD_COMMIT=${ZMUSIC_BUILD_COMMIT}
COPY zmusic/ zmusic/
COPY --from=console /ui/dist/ web/dist/
USER 0:0
ENTRYPOINT ["/usr/local/bin/python", "-I", "-S", "/app/zmusic/container_start.py"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD ["/usr/local/bin/python", "-I", "-S", "/app/zmusic/container_start.py", "python", "-c", "from zmusic.settings import load; from urllib.request import urlopen; p=load('/config/config.yaml').server.proxy_port; urlopen(f'http://127.0.0.1:{p}/healthz',timeout=3).close()"]
CMD ["python", "-m", "zmusic"]
