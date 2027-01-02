#!/bin/bash
set -euo pipefail

uv sync --locked --extra dev --extra code
# The unit checks reach no network; their session needs the cl100k file in tiktoken's cache.
# `make cl100k`'s command: the contributor-lab job's sparse checkout has no Makefile.
uv run --no-sync python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"
uv run --no-sync python dev/contributor-lab/test_lab.py
uv run --no-sync python dev/contributor-lab/check.py "${1:-functional}"
