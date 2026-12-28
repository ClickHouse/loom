#!/usr/bin/env bash
# Two ClickHouse replicas of one shard on two releases, as a rolling upgrade leaves them:
# ch-1 on the newest patch of the oldest minor Loom runs on, ch-2 on the release CI tests
# (`dev/clickhouse_release.sh`), three Keeper nodes, and both replicas pinned to ch-1's
# line with `compatibility`, and given the upgrade guide's `join_algorithm` list, in the
# default profile. The stack of
# dev/docker-compose.ch-replicas-2.yml with a release per replica
# (dev/clickhouse-ci/mixed-pair/).
#
#   eval "$(dev/clickhouse_mixed_pair.sh up)"
#   pytest tests/integration/test_clickhouse_mixed_versions.py
#   dev/clickhouse_mixed_pair.sh down
#
# `up` prints the LOOM_CH_* exports, and in a workflow also appends them to $GITHUB_ENV.
# `roll` starts ch-1 again on ch-2's release with its data: the last restart of the
# upgrade. LOOM_CH_IMAGE_A and LOOM_CH_IMAGE_B pick the releases.
set -euo pipefail

dev=$(cd "$(dirname "$0")" && pwd)
# The releases `up` chose, which `roll` and `down` read.
state="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/loom-clickhouse-mixed-pair.env"

pair() {
  docker compose -f "$dev/docker-compose.ch-replicas-2.yml" \
    -f "$dev/clickhouse-ci/mixed-pair/compose.yml" "$@"
}

load() {
  if [ -f "$state" ]; then
    set -a
    # shellcheck source=/dev/null
    . "$state"
    set +a
  fi
}

case "${1:-}" in
  up)
    old=${LOOM_CH_IMAGE_A:-$(bash "$dev/clickhouse_release.sh" oldest)}
    new=${LOOM_CH_IMAGE_B:-$(bash "$dev/clickhouse_release.sh")}
    line=$(sed -n 's/^.*:\([0-9][0-9]*\.[0-9][0-9]*\)\.[0-9.]*$/\1/p' <<<"$old")
    if [ -z "$line" ]; then
      echo "$old names no release version" >&2
      exit 1
    fi
    {
      echo "LOOM_CH_IMAGE_A=$old"
      echo "LOOM_CH_IMAGE_B=$new"
      echo "LOOM_CLICKHOUSE_IMAGE=$new"
      echo "LOOM_CH_COMPATIBILITY=$line"
    } >"$state"
    load
    pair up -d --wait >&2
    exports=(
      LOOM_CH_HOST=127.0.0.1
      LOOM_CH_PORT=28123
      LOOM_CH_HOST_B=127.0.0.1
      LOOM_CH_PORT_B=28124
      LOOM_CH_USER=loom
      LOOM_CH_PASSWORD=loomdev
      LOOM_CH_DATABASE=loom
      LOOM_CH_SECURE=false
      LOOM_CH_CLUSTER=default
      LOOM_CH_REPLICATED_MERGETREE=true
    )
    printf 'export %s\n' "${exports[@]}"
    if [ -n "${GITHUB_ENV:-}" ]; then
      printf '%s\n' "${exports[@]}" >>"$GITHUB_ENV"
    fi
    ;;
  roll)
    load
    if [ -z "${LOOM_CH_IMAGE_B:-}" ]; then
      echo "no pair is up: run $0 up" >&2
      exit 1
    fi
    LOOM_CH_IMAGE_A=$LOOM_CH_IMAGE_B pair up -d --wait --no-deps ch-1 >&2
    ;;
  down)
    load
    pair down -v >&2
    rm -f "$state"
    ;;
  *)
    echo "usage: $0 up|roll|down" >&2
    exit 2
    ;;
esac
