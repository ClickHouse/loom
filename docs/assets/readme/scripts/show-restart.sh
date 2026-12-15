#!/bin/sh
# Restart the quickstart server and print health when it answers.
# The compose project is the one the installer wrote under ~/.loom.
set -eu
echo "restarting the quickstart server"
docker compose --project-directory "$HOME/.loom" restart loom >/dev/null 2>&1
until curl -fsS http://127.0.0.1:7777/v1/health >/dev/null 2>&1; do
  printf '.'
  sleep 1
done
echo
curl -fsS http://127.0.0.1:7777/v1/health | jq '{status, embedding_model, fake_llm, ch_ok}'
