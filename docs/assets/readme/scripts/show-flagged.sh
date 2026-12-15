#!/bin/sh
# Show the same lesson after the indexed function body changed.
# Run show-lesson.sh first, then change billing.py, commit, and reindex.
set -eu
BASE="${LOOM_BASE_URL:-http://127.0.0.1:7777}"

echo "code.symbol fetch_page"
curl -fsS -X POST "$BASE/v1/code.symbol" \
  -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"code-sample","name":"fetch_page","include_body":false,"include_history":false,"include_examples":false,"include_lessons":true,"lesson_namespaces":["code-sample"]}' \
  | jq -r '
      .definitions[0] as $d
      | $d.lessons[0] as $l
      | "\($d.symbol)  \($d.path):\($d.start_line)-\($d.end_line)\nlesson \($l.memory_key)\ncode_state=\($l.code_state)\nchanged_since=\($l.changed_since)\nrev=\($l.rev)"
    '

echo
echo "memory.get code links"
curl -fsS -X POST "$BASE/v1/memory.get" \
  -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"code-sample","agent":"coding","memory_key":"billing/fetch-page-retries"}' \
  | jq -c '.code[] | {symbol, path, state, changed_since, start_line, end_line}'
