# syntax=docker/dockerfile:1
# 浏览器代码在独立构建阶段完成类型检查，运行镜像无需携带 Node 和开发依赖。
FROM node:22-bookworm-slim AS frontend
WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

# 在同版本 Python 镜像内准备虚拟环境，业务依赖改变时才重建这一层。
FROM python:3.12-slim-bookworm AS backend
WORKDIR /build
COPY requirements.txt requirements-domain.txt ./
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt \
 && /opt/venv/bin/pip check
# 仅部分项目带有合成素材，空目录也能正常构建。
COPY . /build/context/
RUN mkdir -p /build/samples \
 && if [ -d /build/context/docs/samples ]; then cp -a /build/context/docs/samples/. /build/samples/; fi

FROM python:3.12-slim-bookworm AS runtime
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    XDG_CACHE_HOME=/tmp/cache \
    ATLAS_DATA_DIR=/data
# ffmpeg 包同时提供 ffprobe，中文字体用于生成含中文的图片和视频。
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates ffmpeg fonts-noto-cjk \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --gid 10001 atlas \
 && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin atlas \
 && install -d -o atlas -g atlas -m 0750 /data
WORKDIR /srv/atlas
COPY --from=backend /opt/venv /opt/venv
COPY --from=backend /build/samples/ ./docs/samples/
COPY --from=frontend /build/web/dist/ ./web/dist/
COPY app/ ./app/
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=4 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/health', timeout=3).close()"]
# 单进程承载应用生命周期，避免未分配租约的后台任务被多个进程同时领取。
STOPSIGNAL SIGTERM
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--timeout-graceful-shutdown", "35", "--no-access-log"]
