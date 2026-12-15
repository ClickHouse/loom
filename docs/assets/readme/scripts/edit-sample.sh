#!/bin/sh
# Change the indexed body of fetch_page and reindex, so the linked lesson
# reads changed. Run prepare-sample.sh first, and wait until show-lesson.sh
# prints code_state=fresh. Then reindex and wait until show-flagged.sh prints
# code_state=changed.
set -eu
cid="$(docker compose --project-directory "$HOME/.loom" ps -q loom)"
docker exec -u root -i "$cid" sh -c 'cat > /app/var/code_repos/sample-src/billing.py' <<'EOF'
def fetch_page(url: str) -> str:
    return url.strip()


def load_invoice(url: str) -> str:
    return fetch_page(url)
EOF
docker exec -u root "$cid" git -C /app/var/code_repos/sample-src add billing.py
docker exec -u root "$cid" git -C /app/var/code_repos/sample-src \
  -c user.name=sample -c user.email=sample@example.com \
  commit -qm "strip the invoice url"
docker compose --project-directory "$HOME/.loom" exec -T loom \
  loom code backfill --org dev --namespace code-sample --embed
echo "reindexed. wait for the link worker, then: sh docs/assets/readme/scripts/show-flagged.sh"
