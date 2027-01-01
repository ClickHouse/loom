# Loom's chat app: answers chat questions with Loom's assistant. Built from the
# repository root (`docker build -f chat_app/Dockerfile .`), which holds the Python SDK
# the app installs by path.

# Base images are pinned by digest; Renovate (renovate.json) keeps the pins current.
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1 AS builder
COPY --from=ghcr.io/astral-sh/uv:0.12.2@sha256:069a51314a7bb6031777a9273205fe1b0b19e914ef418207d1338b268df641dd /uv /bin/uv
WORKDIR /build
# Dependencies come from chat_app/uv.lock exactly (--locked: the build fails when the
# lock no longer matches pyproject.toml; hashes checked). The lock names the SDK by its
# path from chat_app/, ../sdk/python, so it is copied to /sdk/python.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
# The lock builds Pillow from source: a compiler and the JPEG, zlib and FreeType headers
# (FreeType draws the charts' text).
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libfreetype-dev \
    libjpeg62-turbo-dev \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
COPY sdk/python /sdk/python
COPY chat_app/pyproject.toml chat_app/uv.lock ./
COPY chat_app/loom_chat_app ./loom_chat_app
RUN uv sync --locked --no-editable --no-cache

FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1
# The libraries the Pillow build links.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libfreetype6 \
    libjpeg62-turbo \
    && rm -rf /var/lib/apt/lists/*
COPY LICENSE NOTICE /usr/share/doc/loom-chat-app/
COPY --from=builder /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
# uid/gid 10001 owns no file in the image; the app writes only to mounted volumes.
USER 10001:10001
ENTRYPOINT ["python", "-IBu", "-m", "loom_chat_app.cli"]
CMD ["--config", "/etc/loom-chat-app/config.yaml", "serve"]
