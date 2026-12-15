#!/bin/sh
# Show a lesson linked to a symbol, as an agent reads it before an edit.
# Needs the sample repository indexed and the lesson already saved.
# LOOM_BASE_URL defaults to a quickstart server on this machine.
set -eu
BASE="${LOOM_BASE_URL:-http://127.0.0.1:7777}"

echo "memory.for_file billing.py  (what the edit hook prints)"
curl -fsS -X POST "$BASE/v1/memory.for_file" \
  -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"code-sample","path":"billing.py"}' \
  | jq -r '.rendered'

echo
echo "code.symbol fetch_page"
curl -fsS -X POST "$BASE/v1/code.symbol" \
  -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"code-sample","name":"fetch_page","include_body":false,"include_history":false,"include_examples":false,"include_lessons":true,"lesson_namespaces":["code-sample"]}' \
  | jq -r '
      .definitions[0] as $d
      | $d.lessons[0] as $l
      | "\($d.symbol)  \($d.path):\($d.start_line)-\($d.end_line)\nlesson \($l.memory_key)  code_state=\($l.code_state)  rev=\($l.rev)"
        + (if ($l.changed_since // "") != "" then "  changed_since=\($l.changed_since)" else "" end)
    '
