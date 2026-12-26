#!/usr/bin/env bash
# Python compiler-tier pass: scip-python over the checkout, converted +
# uploaded through the same code.scip_ingest path as the C++ tier.
#
# A delta with a base indexes the window's changed .py and .pyi files and the
# files they import, directly or through other files: a scip-pyrightconfig.json
# (pyright_window.py) includes only the changed files, and the converter's
# --changed-files filter bounds the upload to them. A first run (no base)
# indexes the whole tree, and so does a window that changes the config
# scip-python reads, whose delta carries the whole index. Watermark:
# scip_commit_py (producer-scoped on apply; never touches the C++ scip_commit).
#
# Usage: run_python_delta.sh <checkout> <loom_url>
# Env: LOOM_API_KEY (writer), SCIP_PYTHON (bin), PYTHON (venv python),
#      SCIP_ENV_JSON (environment file; default: empty-env sidecar — the
#      pip-enumeration path can crash, see sourcegraph/scip-python
#      issues #151/#157)
set -euo pipefail

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# as the workers do: no repack inside a fetch of the checkout
NO_GC=(-c gc.auto=0 -c maintenance.auto=false)
# absolute before any cd: the indexing step runs inside the checkout
PY_STUBS=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/python_stubs

CHECKOUT=$(absolute_dir "${1:?checkout path}")
# DELTA_OUT=/path/delta.json run_python_delta.sh <checkout> <base|--full> <head>
# indexes and writes the JSON delta for the code_scip_py_delta worker — no
# upload, no watermark read (the worker owns both). Without DELTA_OUT the
# script uploads: run_python_delta.sh <checkout> <loom_url> [org] [ns].
if [[ -n "${DELTA_OUT:-}" ]]; then
  LOOM_BASE_URL=""
else
  LOOM_BASE_URL=${2:?loom url}
fi
# Optional: address one configured repo entry (multi-repo). Defaults to the
# scalar LOOM_CODE_ORG / LOOM_CODE_NAMESPACE.
ORG_ARG=${3:-}
NS_ARG=${4:-}
SCIP_PYTHON=${SCIP_PYTHON:-scip-python}
# The node heap scip-python runs under (MB): the worker passes code_scip_py_heap_mb,
# capped inside the sandbox on Linux to fit its data limit.
SCIP_PYTHON_HEAP_MB=${SCIP_PYTHON_HEAP_MB:-16384}
if [[ -n "${DELTA_OUT:-}" ]]; then
  BASE=${2:?base sha or --full}
  [[ "$BASE" == "--full" ]] && BASE=""
  HEAD_SHA=${3:?head sha}
  ORG=""
  NS=""
else
  # watermark read needs the server package + .env — run from the loom root,
  # NOT the checkout (a cwd of the indexed repo can import neither)
  # one read: org, namespace, watermark (org/namespace MUST reach the
  # converter — a namespace-scoped writer token 403s on a body without
  # them; the transport then checks GLOBAL roles), the fast tier's git_head
  # (the commit this pass indexes — the checkout's own HEAD only says where
  # the last pass left it), the entry's bare clone, and who may move the
  # checkout: this pass (run under `loom code entry-lock`, the same lock a
  # full C++ re-index holds), the in-process code_scip_py_delta worker, or the go/typescript
  # worker whose checkout it is. "-" stands for an empty field so `read`
  # keeps the columns aligned. An entry another Loom instance indexes ends
  # the read with a non-zero exit, and with it the script: this host
  # fetches and checks out nothing for it.
  IDENT=$(
    cd "$LOOM_ROOT" && ORG_ARG="$ORG_ARG" NS_ARG="$NS_ARG" "$PYTHON" - <<PYEOF
import asyncio, os
from server.core.ch import get_client
from server.settings import settings
async def m():
    c = get_client(); await c.connect()
    from server.code.store.index import CodeRepo
    from server.code.app.index.producer_inference import worker_owns
    from server.code.domain.index.repos import (
        INDEXED_ELSEWHERE,
        configured_repos,
        externally_indexed,
    )
    from server.code.app.index.repo_registry import read_registry_or_exit
    await read_registry_or_exit("run_python_delta")
    repo = CodeRepo()
    org = os.environ.get("ORG_ARG") or settings.code_org
    ns = os.environ.get("NS_ARG") or settings.code_namespace
    cfg = next((r for r in configured_repos() if r.org == org and r.namespace == ns), None)
    if externally_indexed(cfg):
        # this host holds no mirror and no checkout of it: stop before the script
        # reaches git, whatever head the entry's state still names
        raise SystemExit(
            f"run_python_delta: {cfg.label} {INDEXED_ELSEWHERE}: run it on that instance"
        )
    wm = await repo.get_state(org, ns, "scip_commit_py")
    head = await repo.get_state(org, ns, "git_head")
    bare = os.path.abspath(cfg.git_dir or settings.code_git_dir) if cfg else ""
    producer = cfg.scip_producer if cfg else ""
    if cfg and settings.code_scip_py_delta_enabled and await worker_owns(repo, cfg, "python"):
        owner = "worker"
    elif producer in ("go", "typescript"):
        owner = producer  # its in-process worker moves this checkout
    elif cfg and not producer and not await worker_owns(repo, cfg, "python"):
        owner = "none"  # the tree calls for no Python tier
    else:
        owner = "manual"
    print(org, ns, wm or "-", head or "-", bare or "-", owner)
    await c.disconnect()
asyncio.run(m())
PYEOF
  )
  read -r ORG NS BASE HEAD_SHA BARE OWNER <<<"$IDENT"
  [[ "$BASE" == "-" ]] && BASE=""
  if [[ "$OWNER" == "worker" ]]; then
    echo ">> $NS: the code_scip_py_delta worker owns the python tier — skipping"
    exit 0
  fi
  if [[ "$OWNER" == "none" ]]; then
    echo ">> $NS: the tree has no Python build file — no python tier"
    exit 0
  fi
  if [[ "$OWNER" != "manual" ]]; then
    echo ">> $NS: the checkout belongs to the $OWNER worker — skipping the python tier"
    exit 0
  fi
  if [[ "$HEAD_SHA" == "-" ]]; then
    echo ">> $NS: git_head not seeded — nothing to index yet"
    exit 0
  fi
  if [[ "$BASE" == "$HEAD_SHA" ]]; then
    echo ">> python tier current at $HEAD_SHA — nothing to do"
    exit 0
  fi
  # Bring the checkout to git_head. The bare clone is the fetch source the
  # worker uses; when this host user cannot read it (it belongs to the
  # server's uid), the checkout's own origin serves the same commits.
  if ! git -C "$CHECKOUT" cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null; then
    SOURCE=origin
    if [[ "$BARE" != "-" ]] && git -C "$BARE" rev-parse --git-dir >/dev/null 2>&1; then
      SOURCE=$BARE
    fi
    # a remote that refuses a bare-SHA want still serves it through its branches
    git -C "$CHECKOUT" "${NO_GC[@]}" fetch --quiet --recurse-submodules=no "$SOURCE" "$HEAD_SHA" \
      || git -C "$CHECKOUT" "${NO_GC[@]}" fetch --quiet --recurse-submodules=no "$SOURCE"
  fi
  git -C "$CHECKOUT" "${NO_GC[@]}" checkout --quiet --force "$HEAD_SHA"
fi

cd "$CHECKOUT"

CONFIG_CHANGED=0
if [[ -n "$BASE" ]]; then
  require_base "$BASE"
  # every suffix compiler_tiers.SUFFIXES gives this tier, in upper or lower case as
  # owns_path reads one: its watermark vouches for them
  window_files "$WORK" "$BASE" "$HEAD_SHA" '*.[pP][yY]' '*.[pP][yY][iI]'
  # The project's config says which files the index holds: a window that changes it can
  # drop or add any file, changed or not. scip-python reads the first of these at the root
  # that exists, and the harness writes the second when the tree lacks it (below), so it
  # never reads a pyproject.toml.
  mkdir -p "$WORK/config-window"
  window_files "$WORK/config-window" "$BASE" "$HEAD_SHA" scip-pyrightconfig.json pyrightconfig.json
  if [[ -s "$WORK/config-window/changed.txt" || -s "$WORK/config-window/deleted.txt" ]]; then
    CONFIG_CHANGED=1
  fi
  # A root config that is a link reads its target, which a window can change anywhere:
  # while either name is one, at the base or the head, every window counts as a change.
  for rev in "$BASE" "$HEAD_SHA"; do
    links=$(git ls-tree --end-of-options "$rev" -- scip-pyrightconfig.json pyrightconfig.json)
    if [[ "$links" == 120000\ * || "$links" == *$'\n'120000\ * ]]; then
      CONFIG_CHANGED=1
    fi
  done
  if [[ ! -s "$WORK/changed.txt" && ! -s "$WORK/deleted.txt" && "$CONFIG_CHANGED" == 0 ]]; then
    echo ">> no python changes in $BASE..$HEAD_SHA — advancing watermark via empty delta"
    if [[ -n "${DELTA_OUT:-}" ]]; then exit 0; fi # the worker advances the watermark itself
  fi
  # A changed file the index holds no document for (one the project's config excludes,
  # say) is compiled by no build now, and the delta retires its rows: the fast tier's row
  # at the head would read them as current. After a config change, any tracked file is:
  # the pass indexes the whole tree, with no window config, and the delta carries the
  # whole index and retires each tracked file it holds no document for.
  CHANGED_ARGS=(--deleted-files "$WORK/deleted.txt")
  if [[ "$CONFIG_CHANGED" == 1 ]]; then
    echo ">> the python project config changed in $BASE..$HEAD_SHA, or is a link — converting the whole index"
    git_paths ls-files -z -- '*.[pP][yY]' '*.[pP][yY][iI]' >"$WORK/rebuilt.txt"
    CHANGED_ARGS+=(--rebuilt-files "$WORK/rebuilt.txt")
  else
    CHANGED_ARGS+=(--changed-files "$WORK/changed.txt" --rebuilt-files "$WORK/changed.txt")
  fi
else
  echo ">> no scip_commit_py watermark — full python backfill"
  CHANGED_ARGS=()
fi

ENV_JSON=${SCIP_ENV_JSON:-$WORK/env.json}
[[ -f "$ENV_JSON" ]] || echo '[]' >"$ENV_JSON"

# Scope pyright to the repo's own python: a submodule-bearing checkout
# carries ~8K vendored python files under contrib/, which quadruples the
# workspace and OOM-kills node (observed: SIGABRT at 10,348 project
# files vs 2,621 without submodules). Written only when the operator
# hasn't provided one; untracked, so the cpp harness's checkout --force
# leaves it alone.
if [[ ! -f pyrightconfig.json ]]; then
  cat >pyrightconfig.json <<'JSONEOF'
{"exclude": ["contrib", "build*", ".git", "rust", "base/glibc-compatibility"]}
JSONEOF
fi

# scip-python reads scip-pyrightconfig.json before pyrightconfig.json. A window
# config a killed pass left behind would narrow this pass, even a full one, to
# that pass's window, so it is removed before indexing; this pass's own is
# removed when the pass ends.
# shellcheck disable=SC2016 # $PYTHON and $HARNESS_DIR expand when the exit hook runs
on_exit '"$PYTHON" "$HARNESS_DIR/pyright_window.py" clear '"$(printf %q "$CHECKOUT")"
"$PYTHON" "$HARNESS_DIR/pyright_window.py" clear "$CHECKOUT"

if [[ -n "$BASE" && ! -s "$WORK/changed.txt" && "$CONFIG_CHANGED" == 0 ]]; then
  # nothing to read from an index: a zero-byte file is an empty Index, and
  # the delta carries only the window's deletions
  : >"$WORK/index.scip"
else
  if [[ -n "$BASE" && "$CONFIG_CHANGED" == 0 ]]; then
    "$PYTHON" "$HARNESS_DIR/pyright_window.py" write "$CHECKOUT" "$WORK/changed.txt"
  fi
  # scip-python's output also goes to a log: out of memory, node prints its message above a
  # native stack trace longer than the tier's record keeps, so the harness ends with a fixed
  # line that names the heap.
  status=0
  # python_stubs/: packages imported by wildcard that no environment installs
  # (pyright asserts on an unresolved `from x import *`; see its README)
  PYTHONPATH="$PY_STUBS${PYTHONPATH:+:$PYTHONPATH}" \
    NODE_OPTIONS="--max-old-space-size=${SCIP_PYTHON_HEAP_MB}" \
    "$SCIP_PYTHON" index . --project-name clickhouse-py \
    --environment "$ENV_JSON" --output "$WORK/index.scip" 2>&1 \
    | tee "$WORK/scip-python.log" >&2 || status=$?
  if ((status != 0)); then
    # node's two out-of-memory messages, the C++ allocator's, and V8's check on an
    # allocation the kernel refused
    if grep -qE \
      -e 'Allocation failed - (JavaScript heap|process) out of memory' \
      -e 'std::bad_alloc' \
      -e 'Check failed: \(result\.ptr\) != nullptr' \
      "$WORK/scip-python.log"; then
      echo ">> scip-python ran out of memory: heap ${SCIP_PYTHON_HEAP_MB} MiB" >&2
    fi
    exit "$status"
  fi
fi

# upload mode addresses the entry the watermark was read for (ORG / NS)
convert_delta --index "$WORK/index.scip" --commit "$HEAD_SHA" ${BASE:+--base "$BASE"} \
  "${CHANGED_ARGS[@]}" --source-root "$CHECKOUT" --producer scip-python
