#!/usr/bin/env bash
# Python compiler-tier pass: scip-python over the checkout, converted +
# uploaded through the same code.scip_ingest path as the C++ tier.
#
# A delta with a base indexes the window's changed .py files and the files
# they import, directly or through other files: a scip-pyrightconfig.json
# (pyright_window.py) includes only the changed files, and the converter's
# --changed-files filter bounds the upload to them. A first run (no base)
# indexes the whole tree. Watermark: scip_commit_py
# (producer-scoped on apply; never touches the C++ scip_commit).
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

absolute_dir CHECKOUT "${1:?checkout path}"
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
  # (the commit this pass indexes, read in one statement with the tree published
  # with it and the watermark, as the checkout's own HEAD only says where
  # the last pass left it), the entry's bare clone, whether this pass or the
  # in-process code_scip_py_delta worker runs the tier (this pass runs under
  # `loom code entry-lock`, the same lock a full C++ re-index holds), and
  # Python's own checkout when another tier's worker moves the entry's without the entry lock,
  # and why the pass must not move the one it would index in (empty when it may).
  # Each field ends in a NUL, so a path with a space or a newline stays one field. An entry
  # another Loom instance indexes ends the read with a non-zero exit, and with it the
  # script: this host fetches and checks out nothing for it.
  (
    cd "$LOOM_ROOT" && ORG_ARG="$ORG_ARG" NS_ARG="$NS_ARG" CHECKOUT_ARG="$CHECKOUT" "$PYTHON" - <<PYEOF
import asyncio, os, sys
from pathlib import Path
from server.core.ch import get_client
from server.settings import settings
async def m():
    c = get_client(); await c.connect()
    from server.code.store.index import CodeRepo
    from server.code.app.index.producer_inference import HEAD_KEYS, worker_owns
    from server.code.domain.index.repos import (
        INDEXED_ELSEWHERE,
        RepoConfig,
        configured_repos,
        externally_indexed,
    )
    from server.code.app.index.compiler_tier import others_tree, refused_tree, tier_tree
    from server.code.app.index.entry_paths import physical
    from server.code.app.index.repo_registry import read_registry_or_exit
    from server.code.domain.index.compiler_tiers import TIER_PRODUCERS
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
    # one read: the head, the tree published with it and the watermark, as scip-full reads them
    rows = await repo.get_states(org, ns, [*HEAD_KEYS, "scip_commit_py"])
    wm, head = rows.get("scip_commit_py", ""), rows.get("git_head", "")
    bare = physical(cfg.git_dir or settings.code_git_dir) if cfg else ""
    producer = cfg.scip_producer if cfg else ""
    py_worker = settings.code_scip_py_delta_enabled
    # the worker builds the branch tip and this pass git_head: each judges its own commit
    owns = cfg is not None and await worker_owns(repo, cfg, "python", at_head=not py_worker, rows=rows)
    if owns and py_worker:
        owner = "worker"
    elif cfg and not owns:
        # the entry excludes the tier, or neither it nor its tree calls for one
        owner = "excluded" if "python" in cfg.scip_excluded_producers else "none"
    else:
        owner = "manual"
    # every tier's worker but clang's moves the entry's checkout without the entry lock this
    # pass runs under, so Python indexes its own, as its worker would
    moved = cfg and owner == "manual" and producer in TIER_PRODUCERS and producer not in ("clang", "python")
    own = str(tier_tree(cfg, "python")) if moved else ""
    shared = refused_tree(cfg, "python") if moved else ""
    given = os.environ.get("CHECKOUT_ARG")
    if owner == "manual" and not moved and given:
        # a namespace whose entry is gone still moves no other entry's checkout
        judged = cfg or RepoConfig(org, ns, "", "", "", "", (), "")
        shared = others_tree(judged, "python", Path(given))
    fields = (org, ns, wm or "", head or "", bare, owner, own, shared)
    sys.stdout.write("".join(f"{v}\0" for v in fields))
    await c.disconnect()
asyncio.run(m())
PYEOF
  ) >"$WORK/ident"
  for field in ORG NS BASE HEAD_SHA BARE OWNER OWN_CHECKOUT SHARED; do
    IFS= read -r -d '' "$field" || {
      echo "run_python_delta: the identity read ends before $field" >&2
      exit 1
    }
  done <"$WORK/ident"
  if [[ "$OWNER" == "worker" ]]; then
    echo ">> $NS: the code_scip_py_delta worker owns the python tier — skipping"
    exit 0
  fi
  if [[ "$OWNER" == "none" ]]; then
    echo ">> $NS: the tree has no Python build file and the entry names no python tier"
    exit 0
  fi
  if [[ "$OWNER" == "excluded" ]]; then
    echo ">> $NS: scip_excluded_producers drops the python tier, skipping"
    exit 0
  fi
  if [[ -z "$HEAD_SHA" ]]; then
    echo ">> $NS: git_head not seeded — nothing to index yet"
    exit 0
  fi
  if [[ "$BASE" == "$HEAD_SHA" ]]; then
    echo ">> python tier current at $HEAD_SHA — nothing to do"
    exit 0
  fi
  # the worker's own rule, over every configured entry
  if [[ -n "$SHARED" ]]; then
    echo "run_python_delta: ${OWN_CHECKOUT:-$CHECKOUT}: $SHARED" >&2
    exit 1
  fi
  ENTRY_CHECKOUT=""
  if [[ -n "$OWN_CHECKOUT" ]]; then
    # git would follow a link here, or one at the entry's checkout, into a tree someone edits
    if [[ -L "$OWN_CHECKOUT" || "$OWN_CHECKOUT" -ef "$CHECKOUT" ]]; then
      echo "run_python_delta: $OWN_CHECKOUT is a link or the entry's own checkout; give Python a directory of its own there" >&2
      exit 1
    fi
    # a first pass starts it empty; the entry's checkout stays a fetch source below
    ENTRY_CHECKOUT=$CHECKOUT
    # only a listing that succeeded says the directory is empty; `.` keeps a name's newline
    LISTED=.
    if [[ -e "$OWN_CHECKOUT" ]] && ! LISTED=$(ls -A "$OWN_CHECKOUT" && printf .); then
      echo "run_python_delta: cannot list $OWN_CHECKOUT, so it may hold work; make it readable to this user" >&2
      exit 1
    fi
    if [[ "$LISTED" == . ]]; then
      # the compiler worker's mode before git writes into it: 0700, or 2770 in the shared group
      (cd "$LOOM_ROOT" && "$PYTHON" -c 'import sys; from server.code.app.index.repo_modes import make_repo_dir; make_repo_dir(sys.argv[1])' "$OWN_CHECKOUT")
      git init -q "$OWN_CHECKOUT"
    fi
    echo ">> $NS: the $OWN_CHECKOUT checkout holds the python tier beside the entry's"
    absolute_dir CHECKOUT "$OWN_CHECKOUT"
  fi
  # the fetch and forced checkout below would otherwise reach a repository around it
  if ! checkout_root "$CHECKOUT"; then
    echo "run_python_delta: $CHECKOUT is not a standalone git checkout; empty it or clone the repo there" >&2
    exit 1
  fi
  # Fetch git_head from the first source that holds it: the worker's bare clone (unreadable
  # under the server's uid, or a fetch behind), the entry's checkout, then origin.
  if ! git -C "$CHECKOUT" cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null; then
    ENTRY_OK=""
    if [[ -n "$ENTRY_CHECKOUT" ]] && checkout_root "$ENTRY_CHECKOUT"; then
      ENTRY_OK=1
    fi
    if [[ -n "$BARE" ]] && git -C "$BARE" cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null; then
      SOURCE=$BARE
    elif [[ -n "$ENTRY_OK" ]] && git -C "$ENTRY_CHECKOUT" cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null; then
      SOURCE=$ENTRY_CHECKOUT
    elif git -C "$CHECKOUT" remote get-url origin >/dev/null 2>&1; then
      SOURCE=origin
    elif [[ -n "$ENTRY_OK" ]] && origin_url ORIGIN_URL "$ENTRY_CHECKOUT"; then
      # the worker's checkouts name no origin, an operator's clone does
      git -C "$CHECKOUT" remote add origin "$ORIGIN_URL"
      SOURCE=origin
    else
      echo "run_python_delta: nothing serves $HEAD_SHA to $CHECKOUT: neither the bare clone nor a checkout holds it and none names an origin" >&2
      exit 1
    fi
    # a remote that refuses a bare-SHA want still serves it through its branches
    git -C "$CHECKOUT" "${NO_GC[@]}" fetch --quiet --recurse-submodules=no "$SOURCE" "$HEAD_SHA" \
      || git -C "$CHECKOUT" "${NO_GC[@]}" fetch --quiet --recurse-submodules=no "$SOURCE"
  fi
  # what a worker's fetch leaves (SCIP_HEAD_REF): the next pass reads there that Loom made it
  if [[ -n "$OWN_CHECKOUT" ]]; then
    git -C "$CHECKOUT" update-ref refs/loom/scip-head "$HEAD_SHA"
  fi
  git -C "$CHECKOUT" "${NO_GC[@]}" checkout --quiet --force "$HEAD_SHA"
fi

cd "$CHECKOUT"

if [[ -n "$BASE" ]]; then
  require_base "$BASE"
  window_files "$WORK" "$BASE" "$HEAD_SHA" '*.py'
  if [[ ! -s "$WORK/changed.txt" && ! -s "$WORK/deleted.txt" ]]; then
    echo ">> no python changes in $BASE..$HEAD_SHA — advancing watermark via empty delta"
    if [[ -n "${DELTA_OUT:-}" ]]; then exit 0; fi # the worker advances the watermark itself
  fi
  CHANGED_ARGS=(--changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt")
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

if [[ -n "$BASE" && ! -s "$WORK/changed.txt" ]]; then
  # nothing to read from an index: a zero-byte file is an empty Index, and
  # the delta carries only the window's deletions
  : >"$WORK/index.scip"
else
  if [[ -n "$BASE" ]]; then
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
