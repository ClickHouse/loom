#!/usr/bin/env bash
# TypeScript compiler-tier pass: scip-typescript over
# a checkout with its dependencies installed, converted by scip_to_delta.py
# into loom's JSON delta.
#
# Two modes, like run_delta.sh:
#   upload mode   run_typescript_delta.sh <checkout> <loom_url> [org] [namespace]
#                 reads the scip_commit_ts watermark from loom, indexes, and
#                 uploads through code.scip_ingest (producer scip-typescript)
#   DELTA_OUT     DELTA_OUT=/path/delta.json run_typescript_delta.sh <checkout> <base|--full> <head>
#                 the in-server worker's mode: index, convert, write the JSON
#                 delta; no upload, no watermark read. Exits 0 with no file
#                 when no TypeScript file changed and no shared config or
#                 lockfile selected members to reindex.
#
# scip-typescript has no per-file mode, so a named or discovered project is
# indexed as a whole. A delta still bounds the converted output with
# --changed-files, and only the projects that contain those files are indexed
# unless a shared config or lockfile changed.
#
# Env: LOOM_API_KEY (writer; upload mode), SCIP_TYPESCRIPT (bin; `npm i -g
#      @sourcegraph/scip-typescript@0.4.0`, node 22 or 24), PYTHON (venv python),
#      WORKSPACES (--pnpm-workspaces | --yarn-workspaces | ''; inferred),
#      SCIP_TS_PATHS (1 = run scip_ts_paths.py first — needed on an UNBUILT
#      monorepo whose packages export from dist/; default 1), NODE_HEAP_MB,
#      SCIP_TS_PROJECTS (space-separated directories, for a tree whose root is
#      not one project: a directory with a tsconfig.json is indexed through it;
#      one without gets an untracked tsconfig.scip.json that reads its JavaScript,
#      and a package.json stub when it has none, so its symbols are named
#      relative to it instead of to the filesystem root. Both are removed on exit.)
# The checkout needs node_modules (`pnpm install --frozen-lockfile
# --ignore-scripts` is enough) and `pnpm` on PATH for a pnpm workspace.
set -euo pipefail

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

CHECKOUT=$(absolute_dir "${1:?checkout path}")
SCIP_TYPESCRIPT=${SCIP_TYPESCRIPT:-scip-typescript}
NODE_HEAP_MB=${NODE_HEAP_MB:-8192}
SCIP_TS_PATHS=${SCIP_TS_PATHS:-1}
TS_GLOBS=('*.ts' '*.tsx' '*.mts' '*.cts' '*.js' '*.jsx' '*.mjs' '*.cjs')

PROJECTS=()
if [[ -n "${SCIP_TS_PROJECTS:-}" ]]; then
  read -r -a PROJECTS <<<"$SCIP_TS_PROJECTS"
  WORKSPACES=""   # every target below has a tsconfig; inference would write one into the tree
  SCIP_TS_PATHS=0 # the dist-export rewrite is for an unbuilt workspace, not named projects
elif discovered=$("$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" discover "$CHECKOUT") && [[ -n "$discovered" ]]; then
  # umbrella root tsconfig: index member projects instead of loading the root.
  # One path per line (a member directory may contain a space). SCIP_TS_PATHS
  # stays as configured: the rewrite lands in the config each member is indexed
  # through, and in an unbuilt workspace it resolves imports between members.
  mapfile -t PROJECTS <<<"$discovered"
  WORKSPACES=""
fi
# Ownership uses the full discovered set even when a delta indexes a subset,
# so a root-level tsconfig cannot keep documents a more specific member owns.
ALL_PROJECTS=("${PROJECTS[@]}")

if [[ -z "${WORKSPACES+x}" ]]; then
  if [[ -f "$CHECKOUT/pnpm-workspace.yaml" ]]; then
    WORKSPACES=--pnpm-workspaces
  elif grep -q '"workspaces"' "$CHECKOUT/package.json" 2>/dev/null; then
    WORKSPACES=--yarn-workspaces
  elif [[ ! -f "$CHECKOUT/tsconfig.json" ]]; then
    WORKSPACES=--infer-tsconfig
  else WORKSPACES=""; fi
fi

if [[ -n "${DELTA_OUT:-}" ]]; then
  BASE=${2:?base sha or --full}
  HEAD_SHA=${3:?head sha}
  ORG=""
  NS=""
  LOOM_BASE_URL=""
else
  LOOM_BASE_URL=${2:?loom url}
  ORG_ARG=${3:-}
  NS_ARG=${4:-}
  HEAD_SHA=$(git -C "$CHECKOUT" rev-parse HEAD)
  # one read: org, namespace, watermark — from the loom root, never the checkout
  IDENT=$(
    cd "$LOOM_ROOT" && ORG_ARG="$ORG_ARG" NS_ARG="$NS_ARG" "$PYTHON" - <<PYEOF
import asyncio, os
from server.core.ch import get_client
from server.settings import settings
async def m():
    c = get_client(); await c.connect()
    from server.code.store.index import CodeRepo
    org = os.environ.get("ORG_ARG") or settings.code_org
    ns = os.environ.get("NS_ARG") or settings.code_namespace
    wm = await CodeRepo().get_state(org, ns, "scip_commit_ts")
    print(org, ns, wm)
    await c.disconnect()
asyncio.run(m())
PYEOF
  )
  read -r ORG NS BASE <<<"$IDENT"
  BASE=${BASE:---full}
  if [[ "$BASE" == "$HEAD_SHA" ]]; then
    echo ">> typescript tier current at $HEAD_SHA — nothing to do"
    exit 0
  fi
fi

# paths_rewrite [tsconfig...]: scip_ts_paths.py over the given configs, or
# over every workspace package's tsconfig.json when none is given; the same
# files are restored on exit.
paths_rewrite() {
  local args=("$CHECKOUT") cfg
  for cfg in "$@"; do args+=(--config "$cfg"); done
  "$PYTHON" "$HARNESS_DIR/scip_ts_paths.py" "${args[@]}" >&2
  # shellcheck disable=SC2016 # $PYTHON and $HARNESS_DIR expand when the exit hook runs
  on_exit '"$PYTHON" "$HARNESS_DIR/scip_ts_paths.py" '"$(printf '%q ' "${args[@]}")"'--restore >/dev/null 2>&1'
}

# index_workspace: scip-typescript over the checkout into $WORK/index.scip.
# Everything it writes into the tree (the tsconfig paths, a named project's
# tsconfig.scip.json and package.json stub) is undone on exit.
index_workspace() {
  local targets=() configs=() proj
  for proj in "${PROJECTS[@]}"; do
    proj=${proj%/}
    # An umbrella reference may name a tsconfig file (e.g. tsconfig.build.json).
    if [[ -f "$proj" ]]; then
      targets+=("$proj")
      configs+=("$proj")
      continue
    fi
    [[ -d "$proj" ]] || {
      echo ">> project $proj is not in the tree — skipped" >&2
      continue
    }
    if [[ -f "$proj/tsconfig.json" ]]; then
      targets+=("$proj")
      configs+=("$proj/tsconfig.json")
      continue
    fi
    on_exit "rm -f $(printf %q "$proj/tsconfig.scip.json")"
    cat >"$proj/tsconfig.scip.json" <<'JSONEOF'
{"compilerOptions": {"allowJs": true, "checkJs": false, "noEmit": true, "target": "es2022",
  "module": "nodenext", "moduleResolution": "nodenext", "skipLibCheck": true},
 "include": ["**/*.ts", "**/*.tsx", "**/*.mts", "**/*.cts", "**/*.js", "**/*.jsx", "**/*.mjs", "**/*.cjs"],
 "exclude": ["node_modules"]}
JSONEOF
    if [[ ! -f "$proj/package.json" ]]; then
      on_exit "rm -f $(printf %q "$proj/package.json")"
      printf '{"name": "scip-%s", "version": "0.0.0", "private": true}\n' "${proj//\//-}" >"$proj/package.json"
    fi
    targets+=("$proj/tsconfig.scip.json")
    configs+=("$proj/tsconfig.scip.json")
  done
  if [[ "$SCIP_TS_PATHS" == "1" ]]; then
    # A member list rewrites exactly the configs the indexer is given.
    if [[ ${#ALL_PROJECTS[@]} -eq 0 ]]; then
      paths_rewrite
    elif [[ ${#configs[@]} -gt 0 ]]; then
      paths_rewrite "${configs[@]}"
    fi
  fi
  local ws=()
  [[ -n "$WORKSPACES" ]] && ws=("$WORKSPACES")
  # One indexer process per member: scip-typescript walks every target in a
  # single process and shares its source-file cache across them, so passing
  # the whole umbrella as arguments keeps the same heap growth the root
  # pass already hits. Isolated runs drop that cache between members.
  local parts=() target part i=0
  if [[ ${#targets[@]} -eq 0 ]]; then
    # No member list: a regular root tsconfig (or a pnpm/yarn workspace)
    # is indexed by invoking scip-typescript on the checkout with only the
    # workspace flags. A member list whose members were all skipped, or a
    # delta that selected none (only TypeScript files no member owns changed), still
    # writes an empty index: the root pass is what the list exists to avoid.
    if [[ ${#ALL_PROJECTS[@]} -eq 0 ]]; then
      NODE_OPTIONS="--max-old-space-size=$NODE_HEAP_MB" \
        "$SCIP_TYPESCRIPT" index "${ws[@]}" --output "$WORK/index.scip" >&2
    else
      : >"$WORK/index.scip"
    fi
    return
  fi
  # A member whose indexer fails leaves the others: its files go to the converter
  # as failed, so the server keeps their rows and marks them stale. With
  # SCIP_STOP_ON_FAILED_DOCUMENT=1, a member killed by a signal, or when every
  # member failed, the pass fails.
  local indexed=() failed=() rc
  for target in "${targets[@]}"; do
    part="$WORK/index.part.$i.scip"
    rc=0
    NODE_OPTIONS="--max-old-space-size=$NODE_HEAP_MB" \
      "$SCIP_TYPESCRIPT" index "${ws[@]}" "$target" --output "$part" >&2 || rc=$?
    i=$((i + 1))
    if [[ $rc -ne 0 ]]; then
      echo ">> member $target failed (exit $rc)" >&2
      # Above 128 the indexer was killed by a signal (a V8 heap abort is 134, a
      # SIGKILL 137), not stopped by its sources: the pass fails, so the watermark
      # stays and the next pass retries the member. scip-typescript's own errors
      # (a tsconfig it cannot load, no file indexed) and an uncaught exception exit 1.
      [[ $rc -gt 128 ]] && exit "$rc"
      [[ "${SCIP_STOP_ON_FAILED_DOCUMENT:-0}" == "1" ]] && exit "$rc"
      failed+=("$target")
      continue
    fi
    parts+=("$part")
    indexed+=("$target")
  done
  if [[ ${#indexed[@]} -eq 0 ]]; then
    echo ">> every member failed — no delta" >&2
    exit 1
  fi
  # Always merge so a single member that followed project references
  # also drops documents it does not own.
  local merge_args=() t
  for t in "${indexed[@]}"; do
    merge_args+=(--project "$t")
  done
  for t in "${ALL_PROJECTS[@]}"; do
    merge_args+=(--known-project "$t")
  done
  if [[ ${#failed[@]} -gt 0 ]]; then
    # Every file a failed member owns: the converter lists only the delta's own as
    # skipped (`DeltaStream.tail`) and needs the rest to know which references
    # lost their definition.
    git_paths ls-files -- "${TS_GLOBS[@]}" >"$WORK/candidates.txt"
    for t in "${failed[@]}"; do
      merge_args+=(--failed-project "$t")
    done
    merge_args+=(--paths "$WORK/candidates.txt" --failed-paths "$WORK/failed.txt")
    CONVERT_ARGS+=(--failed-files "$WORK/failed.txt")
  fi
  "$PYTHON" "$HARNESS_DIR/scip_merge_indexes.py" --output "$WORK/index.scip" \
    "${merge_args[@]}" "${parts[@]}"
}

cd "$CHECKOUT"
CONVERT_ARGS=(--index "$WORK/index.scip" --commit "$HEAD_SHA")
CONFIG_ONLY_REBUILD=0
if [[ "$BASE" != "--full" ]]; then
  require_base "$BASE"
  window_files "$WORK" "$BASE" "$HEAD_SHA" "${TS_GLOBS[@]}"
  if [[ ${#PROJECTS[@]} -gt 0 ]]; then
    # The convert window is TypeScript-only; the project filter also needs
    # shared configs and lockfiles so a mixed window falls back to every member.
    mkdir -p "$WORK/project-window"
    window_files "$WORK/project-window" "$BASE" "$HEAD_SHA"
    filter_args=()
    [[ -s "$WORK/project-window/changed.txt" ]] && filter_args+=(--changed-file-list "$WORK/project-window/changed.txt")
    [[ -s "$WORK/project-window/deleted.txt" ]] && filter_args+=(--deleted-file-list "$WORK/project-window/deleted.txt")
    filtered=$("$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" filter "${filter_args[@]}" -- "${PROJECTS[@]}")
    if [[ -n "$filtered" ]]; then
      mapfile -t PROJECTS <<<"$filtered"
    else
      # An empty filter is a real empty selection (e.g. an unowned
      # package.json or TypeScript file). Do not keep the full member set.
      PROJECTS=()
    fi
    # A package manifest, lockfile, or tsconfig in a selected member (or a
    # shared root config) can change resolution. Convert the full selected
    # indexes; keep TypeScript deletions so removed files still drop out
    # of the compiler rows. An unowned config does not rebuild anyone.
    if [[ ${#PROJECTS[@]} -gt 0 ]] \
      && "$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" has-config "${filter_args[@]}"; then
      CONFIG_ONLY_REBUILD=1
    fi
  fi
  if [[ ! -s "$WORK/changed.txt" && ! -s "$WORK/deleted.txt" && "$CONFIG_ONLY_REBUILD" != "1" ]]; then
    echo ">> no TypeScript changes in $BASE..$HEAD_SHA"
    if [[ -n "${DELTA_OUT:-}" ]]; then exit 0; fi # the worker advances the watermark itself
    echo ">> advancing watermark via empty delta"
  fi
  if [[ "$CONFIG_ONLY_REBUILD" == "1" ]]; then
    if [[ -s "$WORK/changed.txt" || -s "$WORK/deleted.txt" ]]; then
      echo ">> mixed window with a config change — converting full member indexes"
    else
      echo ">> config-only window — reindexing selected members"
    fi
    CONVERT_ARGS+=(--base "$BASE")
    if [[ -s "$WORK/deleted.txt" ]]; then
      CONVERT_ARGS+=(--deleted-files "$WORK/deleted.txt")
    fi
  else
    CONVERT_ARGS+=(--base "$BASE" --changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt")
  fi
else
  echo ">> no scip_commit_ts watermark — full TypeScript backfill"
  CONVERT_ARGS+=(--full)
fi

if [[ "$BASE" != "--full" && ! -s "$WORK/changed.txt" && "$CONFIG_ONLY_REBUILD" != "1" ]]; then
  # nothing to read from an index: a zero-byte file is an empty Index, and
  # the delta carries only the window's deletions
  : >"$WORK/index.scip"
else
  index_workspace
fi

# upload mode addresses the entry the watermark was read for (ORG / NS)
convert_delta "${CONVERT_ARGS[@]}" --source-root "$CHECKOUT" --producer scip-typescript
