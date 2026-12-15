#!/bin/sh
# Code search, a caller, and a cited document. Needs the sample index and the refunds note.
set -eu
BASE="${LOOM_BASE_URL:-http://127.0.0.1:7777}"

echo "code.search  fetch_page"
curl -fsS -X POST "$BASE/v1/code.search" \
  -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"code-sample","query":"fetch_page","top_k":3,"bodies":"none","annotate":false,"include_lessons":false}' \
  | jq -r '.results[:3][] | "\(.path)  \(.symbol)"'

echo
echo "code.callers fetch_page"
curl -fsS -X POST "$BASE/v1/code.callers" \
  -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"code-sample","name":"fetch_page"}' \
  | jq -r '.edges[:3][] | "\(.from_symbol) calls \(.to_symbol)  \(.path):\(.line)"'

echo
echo "knowledge.search  refund second approver"
curl -fsS -X POST "$BASE/v1/knowledge.search" \
  -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"local","query":"when does a refund need a second approver","top_k":1,"namespace_scope":"this","search_mode":"lexical"}' \
  | jq -r '.results[0] | "\(.source_uri)  revision \(.revision)\n\(.content)"'
