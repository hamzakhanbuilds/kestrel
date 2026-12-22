# syntax=docker/dockerfile:1
# Trading Bot customer image.  Build:  docker build -f deploy/Dockerfile -t trading-bot:1.1.0rc1 .
# Release builds pin the base image by digest (--build-arg BASE_IMAGE=python:3.12-slim-bookworm@sha256:...).
ARG BASE_IMAGE=python:3.12-slim-bookworm

FROM ${BASE_IMAGE} AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
RUN pip install --no-cache-dir uv==0.9.5
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
COPY bot ./bot
# the lock file is authoritative: an out-of-date lock fails the build instead of resolving something new
RUN uv sync --frozen --no-dev --no-editable --extra all

FROM ${BASE_IMAGE} AS runtime
LABEL org.opencontainers.image.title="trading-bot" \
      org.opencontainers.image.description="Multi-market trading bot (customer edition)" \
      org.opencontainers.image.licenses="Proprietary"
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH="/opt/venv/bin:${PATH}" \
    BOT__DATA_DIR=/data TZ=UTC MULTIDICT_NO_EXTENSIONS=1
RUN groupadd --system --gid 10001 bot \
 && useradd --system --uid 10001 --gid bot --home-dir /data --shell /usr/sbin/nologin bot \
 && mkdir -p /data && chown bot:bot /data && chmod 700 /data
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8443
# healthy = the bot answers on its private control socket
HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
  CMD ["bot", "--data-dir", "/data", "status"]
ENTRYPOINT ["bot"]
CMD ["run"]
