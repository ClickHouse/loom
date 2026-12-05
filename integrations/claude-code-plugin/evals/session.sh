#!/usr/bin/env bash
# Sourced by each case's scaffold script. A run executes that script in the run's empty
# workspace, with HOME set to the run's temporary home, before the session starts.
set -euo pipefail

# The plugin's hooks run in the session. A case can pass it only EVAL_* variables, which
# the hooks do not read, so they send to their default address. A test names another in
# SCAFFOLD_SERVER_ADDRESS.
address="${SCAFFOLD_SERVER_ADDRESS:-localhost:7777}"
if (exec 3<>"/dev/tcp/${address%:*}/${address##*:}") 2>/dev/null; then
  echo "Something accepts connections at $address, where the plugin's hooks send a session." >&2
  echo "A case's session reaches no server: stop it, then run again." >&2
  exit 1
fi

# With a saved token the session-start hook attempts no sign-up and prints no notice.
# The token is a placeholder: no server is there to read it.
mkdir -p "$HOME/.loom"
printf '{"token": "placeholder"}\n' >"$HOME/.loom/config.json"
