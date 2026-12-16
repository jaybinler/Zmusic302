FROM node:24-bookworm-slim AS console
WORKDIR /ui
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt && pip check
COPY zmusic/ zmusic/
COPY --from=console /ui/dist/ web/dist/
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 CMD ["python", "-c", "from zmusic.settings import load; from urllib.request import urlopen; p=load('/config/config.yaml').server.proxy_port; urlopen(f'http://127.0.0.1:{p}/healthz',timeout=3).close()"]
CMD ["python", "-m", "zmusic"]
