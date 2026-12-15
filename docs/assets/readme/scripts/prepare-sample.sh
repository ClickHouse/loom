#!/bin/sh
# Build the tiny repository the README GIFs search and link against, copy it
# into the quickstart container, and index it. Then save the lesson and the
# refunds note. Re-run the tapes after this, and after edit-sample.sh for the
# flagged GIF.
#
# Expects the quickstart stack in ~/.loom, single-user, auth off, and a shell
# that can run docker. The code-link worker must be on (it is, by default).
# Settle and interval of 10 seconds make the link pass finish sooner:
#   LOOM_MEMORY_CODE_LINKS_SETTLE_SECONDS=10
#   LOOM_MEMORY_CODE_LINKS_INTERVAL_SECONDS=10
#   LOOM_CODE_REPOS_JSON=[{"org":"dev","namespace":"code-sample","repo":"acme/billing","git_remote":"/app/var/code_repos/sample-src","git_branch":"main","public":true,"scip_producer":"python"}]
# Recreate the loom service after editing ~/.loom/.env.
set -eu
ROOT="$(CDPATH= cd -- "$(dirname "$0")/../../../.." && pwd)"
cd "$ROOT"
SRC="$(mktemp -d)"
trap 'rm -rf "$SRC"' EXIT
mkdir -p "$SRC"
cat >"$SRC/pyproject.toml" <<'EOF'
[project]
name = "billing"
version = "0.1.0"
EOF
cat >"$SRC/billing.py" <<'EOF'
def fetch_page(url: str) -> str:
    return url


def load_invoice(url: str) -> str:
    return fetch_page(url)
EOF
cat >"$SRC/REFUNDS.md" <<'EOF'
# Refunds

A refund over 100 needs a second approver.
fetch_page loads the invoice page before the refund is sent.
EOF
git -C "$SRC" init -q -b main
git -C "$SRC" add pyproject.toml billing.py REFUNDS.md
git -C "$SRC" -c user.name=sample -c user.email=sample@example.com commit -qm "billing fixture"
cid="$(docker compose --project-directory "$HOME/.loom" ps -q loom)"
docker exec -u root "$cid" mkdir -p /app/var/code_repos/sample-src
docker cp "$SRC/." "$cid:/app/var/code_repos/sample-src"
docker compose --project-directory "$HOME/.loom" exec -T loom \
  loom code init --org dev --namespace code-sample
docker compose --project-directory "$HOME/.loom" exec -T loom \
  loom code backfill --org dev --namespace code-sample --embed
BASE="${LOOM_BASE_URL:-http://127.0.0.1:7777}"
curl -fsS -X POST "$BASE/v1/memory.set" -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"code-sample","agent":"coding","memory_key":"billing/fetch-page-retries","value":"`fetch_page()` retries when the invoice page answers 115. A bare return of the url skips that retry.","files":["billing.py"]}' \
  >/dev/null
curl -fsS -X POST "$BASE/v1/knowledge.add" -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"local","source_uri":"runbooks/refunds.md","title":"Refunds","content":"# Refunds\n\nA refund over 100 needs a second approver.\nfetch_page loads the invoice page before the refund is sent.\n"}' \
  >/dev/null
echo "indexed. wait for the link worker, then: sh docs/assets/readme/scripts/show-lesson.sh"
