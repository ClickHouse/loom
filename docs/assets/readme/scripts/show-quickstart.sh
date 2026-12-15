#!/bin/sh
# The quickstart check: health, then save, read, and search one memory. No token.
set -eu
BASE="${LOOM_BASE_URL:-http://127.0.0.1:7777}"

echo "GET /v1/health"
curl -fsS "$BASE/v1/health" | jq '{status, embedding_model, fake_embedding, fake_llm, ch_ok}'

echo
echo "memory.set deploy_window"
curl -fsS -X POST "$BASE/v1/memory.set" -H 'Content-Type: application/json' \
  -d '{"memory_key":"deploy_window","value":"Tue and Thu only; never Friday."}' \
  | jq '{status, memory_key, namespace}'

echo
echo "memory.get deploy_window"
curl -fsS -X POST "$BASE/v1/memory.get" -H 'Content-Type: application/json' \
  -d '{"memory_key":"deploy_window"}' | jq '{found, value}'

echo
echo "memory.search  when can we deploy?"
curl -fsS -X POST "$BASE/v1/memory.search" -H 'Content-Type: application/json' \
  -d '{"query":"when can we deploy?"}' \
  | jq '{abstain, excerpt: .results[0].content_excerpt}'
