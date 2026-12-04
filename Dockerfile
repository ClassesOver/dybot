ARG PYTHON_BASE=docker.m.daocloud.io/library/python:3.12-slim
FROM ghcr.io/astral-sh/uv:0.10.8 AS uv
FROM ${PYTHON_BASE} AS api

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/dybot \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/opt/dybot/.venv/bin:$PATH"

USER root
WORKDIR /opt/dybot

COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv sync --locked --no-dev --no-install-project --no-cache

RUN sed -i -E \
      -e 's#https?://deb.debian.org/debian-security#https://repo.huaweicloud.com/debian-security#g' \
      -e 's#https?://deb.debian.org/debian#https://repo.huaweicloud.com/debian#g' \
      -e 's#https?://security.debian.org/debian-security#https://repo.huaweicloud.com/debian-security#g' \
      /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends libreoffice-writer python3-uno fontconfig fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

COPY alembic.ini ./
COPY dybot ./dybot
COPY plugins/dybot ./plugins/dybot
COPY migrations ./migrations
COPY scripts ./scripts
COPY web/dist ./web/dist

RUN install -d -m 0750 -o 10001 -g 10001 /var/lib/dybot/workspaces
USER 10001:10001
EXPOSE 8000
ENTRYPOINT []

CMD ["python", "-m", "uvicorn", "dybot.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]

FROM ${PYTHON_BASE} AS e2e-runner

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/dybot \
    UV_PYTHON_DOWNLOADS=never \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright \
    PATH="/opt/dybot/.venv/bin:$PATH"

USER root
WORKDIR /opt/dybot

COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --group dev --extra testbot --no-install-project --no-cache \
    && python -m pytest --version \
    && mkdir -p "$PLAYWRIGHT_BROWSERS_PATH" \
    && chmod 755 "$PLAYWRIGHT_BROWSERS_PATH" \
    && sed -i -E \
      -e 's#https?://deb.debian.org/debian-security#https://repo.huaweicloud.com/debian-security#g' \
      -e 's#https?://deb.debian.org/debian#https://repo.huaweicloud.com/debian#g' \
      -e 's#https?://security.debian.org/debian-security#https://repo.huaweicloud.com/debian-security#g' \
      /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && python -m playwright --version \
    && python -m playwright install --with-deps chromium

COPY alembic.ini ./
COPY dybot ./dybot
COPY migrations ./migrations
COPY scripts ./scripts
COPY web/dist ./web/dist

USER 10001:10001
CMD ["python", "-m", "dybot.runtime.runner"]
