#!/bin/sh
# Show the commands a coding agent runs when asked to change fetch_page().
# The block is the Claude Code pre-edit hook's own stdout (additionalContext),
# and billing.py is the file in the checkout. Nothing here is typed by hand.
#
#   LOOM_BASE_URL=http://127.0.0.1:7777 \
#   LOOM_DEMO_CHECKOUT=/path/to/checkout \
#   sh docs/assets/readme/scripts/show-agent-edit.sh
#
# The hook reads LOOM_API_KEY, or ~/.loom/token, the same way an install does.
# LOOM_ORG and LOOM_NAMESPACE override the token's claims. LOOM_DEMO_PAUSE
# (seconds) holds between the ask, the hook, and the file. The checkout needs
# an origin remote so the hook can name the indexed repository.
set -eu
base="${LOOM_BASE_URL:-http://127.0.0.1:7777}"
checkout="${LOOM_DEMO_CHECKOUT:?set LOOM_DEMO_CHECKOUT}"
pause="${LOOM_DEMO_PAUSE:-0}"
root=$(CDPATH= cd -- "$(dirname "$0")/../../../.." && pwd)
hook="$root/integrations/claude-code-plugin/hooks/loom-file-context.mjs"

if [ -z "${LOOM_API_KEY:-}" ] && [ -f "${HOME}/.loom/token" ]; then
  LOOM_API_KEY=$(cat "${HOME}/.loom/token")
  export LOOM_API_KEY
fi

cd "$checkout"
printf '%s\n\n' 'change fetch_page() in billing.py'
# shellcheck disable=SC2039
sleep "$pause"

payload=$(jq -n --arg cwd "$checkout" '{
  hook_event_name: "PreToolUse",
  session_id: ("readme-" + (now | tostring)),
  cwd: $cwd,
  tool_name: "Edit",
  tool_input: {file_path: "billing.py"}
}')
block=$(
  LOOM_BASE_URL="$base" node "$hook" PreToolUse <<EOF | jq -r '.hookSpecificOutput.additionalContext // empty'
$payload
EOF
)
if [ -z "$block" ]; then
  printf '%s\n' 'The file-context hook returned nothing.' >&2
  exit 1
fi
printf '%s\n' "$block" | fold -s -w 100
printf '\n'
# shellcheck disable=SC2039
sleep "$pause"

printf '%s\n' 'billing.py'
cat -n billing.py
printf '\n'
if printf '%s' "$block" | grep -q 'do not strip' && grep -q 'url.strip' billing.py; then
  printf '%s\n' \
    'billing.py returns url.strip().' \
    'The lesson says not to strip it.' \
    'The lesson does not match the function, so the edit leaves the code as it is.'
fi
