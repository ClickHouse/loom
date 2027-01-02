# Loom Lite single-container MCP image (stdio mode on embedded chDB).
#
# Built from the repository root (`docker build -f lite/Dockerfile .`).
# Runs `clickhouse-loom-lite --stdio` as an unprivileged user (`loom`, uid/gid 999),
# keeping embedded chDB data in `/home/loom/.loom/lite` (mount a named volume there to
# persist memories across container restarts).

# Base images are pinned by digest; Renovate (renovate.json) keeps the pins current.
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1 AS py-builder
COPY --from=ghcr.io/astral-sh/uv:0.12.2@sha256:069a51314a7bb6031777a9273205fe1b0b19e914ef418207d1338b268df641dd /uv /bin/uv
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libjpeg62-turbo-dev \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock README.md hatch_build.py ./
COPY server ./server
COPY sdk ./sdk
COPY extractor/loom_extractor ./extractor/loom_extractor
COPY schemas ./schemas
COPY skills/loom ./skills/loom
COPY bench/fixtures/code_calibration_probes.jsonl ./bench/fixtures/code_calibration_probes.jsonl
COPY docs ./docs
COPY integrations/code-hook ./integrations/code-hook
COPY lite/pyproject.toml /tmp/lite-pyproject.toml
# Dependencies come from uv.lock exactly (--locked: hashes checked), and chdb-core is
# installed from the floor declared in lite/pyproject.toml (binary wheel only).
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
RUN uv sync --locked --no-editable --no-cache \
    --extra aws --extra code --extra extractor --extra lemma --extra local-embedder \
    && engine=$(python3 -c 'import tomllib; r = tomllib.load(open("/tmp/lite-pyproject.toml", "rb"))["tool"]["hatch"]["metadata"]["hooks"]["custom"]["requires"]; print(next(x for x in r if x.startswith("chdb-core")))') \
    && uv pip install --python /opt/venv/bin/python --no-cache --no-deps --only-binary=:all: "$engine" \
    && rm /tmp/lite-pyproject.toml \
    && printf '%s\n' \
        '#!/opt/venv/bin/python' \
        'from server.cli._entrypoint import lite_main' \
        'if __name__ == "__main__":' \
        '    raise SystemExit(lite_main())' \
        >/opt/venv/bin/clickhouse-loom-lite \
    && chmod 0755 /opt/venv/bin/clickhouse-loom-lite

# Pre-fetch the pinned local embedding model and default local reranker so `docker run -i`
# starts immediately and works without outbound network access.
FROM py-builder AS local-models
RUN LOOM_LOCAL_EMBEDDING_MODEL_DIR=/models /opt/venv/bin/python -m server.embedding.local_models fetch bge-small \
    && LOOM_LOCAL_EMBEDDING_MODEL_DIR=/models /opt/venv/bin/python -m server.embedding.local_models fetch-reranker jina-v1-tiny

FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    git \
    libjpeg62-turbo \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system safe.directory '*'
ARG LOOM_BUILD_COMMIT=""
COPY LICENSE NOTICE THIRD_PARTY_NOTICES /usr/share/doc/loom-lite/
COPY --from=py-builder /opt/venv /opt/venv

RUN groupadd -r -g 999 loom && useradd -r -u 999 -g loom -m -d /home/loom loom \
    && install -d -o loom -g loom -m 0700 /home/loom/.loom /home/loom/.loom/lite
COPY --from=local-models --chown=loom:loom /models /models
USER loom
WORKDIR /home/loom

ENV HOME=/home/loom \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LOOM_BUILD_COMMIT=${LOOM_BUILD_COMMIT} \
    LOOM_CHDB_PATH=/home/loom/.loom/lite \
    LOOM_LOCAL_EMBEDDING_MODEL_DIR=/models

VOLUME ["/home/loom/.loom/lite"]

ENTRYPOINT ["clickhouse-loom-lite"]
CMD ["--stdio"]
