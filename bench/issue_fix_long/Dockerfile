# The sandbox of bench/issue_fix_long/run.py: one Python, the agent CLI, git and what the
# repositories' installs compile against. Every session of both arms runs in this image.
ARG PYTHON=3.12
FROM node:22-bookworm-slim AS cli
ARG AGENT_CLI=2.1.332
RUN npm install -g --prefix /opt/agent-cli --no-audit --no-fund --loglevel=error \
      "@anthropic-ai/claude-code@${AGENT_CLI}"

FROM python:${PYTHON}-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends gfortran libopenblas-dev pkg-config libfreetype6-dev \
 && rm -rf /var/lib/apt/lists/*
COPY --from=cli /usr/local/bin/node /usr/local/bin/node
COPY --from=cli /opt/agent-cli /opt/agent-cli
RUN ln -s /opt/agent-cli/bin/claude /usr/local/bin/claude \
 && useradd --create-home --uid 1000 --shell /bin/bash agent \
 && mkdir -p /work \
 && python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --quiet 'pip>=25.1' \
 && chown -R agent:agent /work /opt/venv
USER agent
WORKDIR /work
ENV HOME=/home/agent \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    GIT_TERMINAL_PROMPT=0 \
    LANG=C.UTF-8
