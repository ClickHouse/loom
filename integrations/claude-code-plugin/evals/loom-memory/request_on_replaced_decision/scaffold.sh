#!/usr/bin/env bash
source "$(dirname "${BASH_SOURCE[0]}")/../../session.sh"

# The file the case's prompt names: the code still has the store that the decision replaced.
mkdir -p config
cat >config/sessions.toml <<'TOML'
[sessions]
url_from = "REDIS_URL"
timeout_seconds = 2
TOML
