#!/bin/sh
# Print the block Loom hands an agent before it edits a file.
# The text is the server memory.for_file rendered field, which the
# Claude Code and Codex pre-edit hook injects as-is.
#
#   LOOM_BASE_URL=http://127.0.0.1:7777 \
#   LOOM_DEMO_REPO_TAG=repo:<id> \
#   sh docs/assets/readme/scripts/show-before-edit.sh
#
# LOOM_DEMO_ORG, LOOM_DEMO_NAMESPACE and LOOM_DEMO_PATH override the sample.
set -eu
base="${LOOM_BASE_URL:-http://127.0.0.1:7777}"
tag="${LOOM_DEMO_REPO_TAG:?set LOOM_DEMO_REPO_TAG}"
org="${LOOM_DEMO_ORG:-dev}"
ns="${LOOM_DEMO_NAMESPACE:-local}"
path="${LOOM_DEMO_PATH:-billing.py}"
body=$(jq -n \
  --arg org "$org" \
  --arg ns "$ns" \
  --arg path "$path" \
  --arg tag "$tag" \
  '{org:$org,namespace:$ns,agent:"coding",path:$path,tags:[$tag]}')
curl -fsS -X POST "$base/v1/memory.for_file" \
  -H 'Content-Type: application/json' \
  -d "$body" | jq -r .rendered | fold -s -w 88
