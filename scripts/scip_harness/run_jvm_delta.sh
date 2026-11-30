#!/usr/bin/env bash
# JVM compiler-tier pass, one module or many: one scip-java run per `pom.xml`
# directory (scip-java drives a single module's Maven build — from a
# multi-module root it builds but writes no index), each converted with
# `--path-prefix <dir>` so the delta's paths are repository-relative, then
# uploaded as its own batch (or written to DELTA_OUT_DIR/<dir with / as
# __>.json; the root module, prefix "", to DELTA_OUT_DIR/.json).
#
# The Scala route rides the same build: a root `mvn install` emits every
# module's .semanticdb wherever a pom declares the semanticdb-scalac plugin
# (and installs sibling artifacts, so a module's scip-java build resolves
# them), and the converter folds those documents into the module's index.
#
#   upload mode    run_jvm_delta.sh <checkout> <loom_url> [org] [namespace]
#   DELTA_OUT_DIR  DELTA_OUT_DIR=/path run_jvm_delta.sh <checkout> --full <head>
#                  DELTA_OUT_DIR=/path run_jvm_delta.sh <checkout> <base> <head>
#                  (per module, only the JVM files the window changed or
#                  deleted; a module with none is skipped)
#
# A producer whose build fails is a skip line on stderr ("skip <dir>: mvn
# failed: …"), never a dead pass — the other producer still delivers what it
# can. scip-java exiting 0 without an index is the norm for a Scala-only
# module, not a failure.
#
# Measured on a public Scala tree (Apache Spark's sql/catalyst module): 431
# files → 293,714 occurrences convert in ~3 s; a delta of 19,078 symbols and
# 126k call edges applies and answers code.symbol and code.callers.
#
# Env: LOOM_API_KEY (writer; upload mode), SCIP_JAVA (the scip-java command:
#      a launcher on PATH or the release jar's), MAVEN (mvn), PYTHON (venv
#      python), MODULES (a newline list of module dirs to run instead of
#      every pom.xml; e.g. the ones a merge touched).
set -euo pipefail

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# as the workers do: no repack inside a fetch of the checkout
NO_GC=(-c gc.auto=0 -c maintenance.auto=false)

CHECKOUT=$(absolute_dir "${1:?checkout path}")
SCIP_JAVA=${SCIP_JAVA:-scip-java}
MAVEN=${MAVEN:-mvn}
unset DELTA_OUT # one delta per module: DELTA_OUT_DIR names where they go

if [[ -n "${DELTA_OUT_DIR:-}" ]]; then
  BASE=${2:?base sha or --full}
  [[ "$BASE" == "--full" ]] && BASE=""
  HEAD_SHA=${3:?head sha}
  LOOM_BASE_URL=""
  ORG=""
  NS=""
  mkdir -p "$DELTA_OUT_DIR"
else
  LOOM_BASE_URL=${2:?loom url}
  # Optional: address one configured repo entry (multi-repo). Defaults to the
  # scalar LOOM_CODE_ORG / LOOM_CODE_NAMESPACE.
  ORG_ARG=${3:-}
  NS_ARG=${4:-}
  # watermark read needs the server package + .env — run from the loom root,
  # NOT the checkout (a cwd of the indexed repo can import neither).
  # One read: org, namespace, watermark (org/namespace MUST reach the
  # converter — a namespace-scoped writer token 403s on a body without
  # them; the transport then checks GLOBAL roles), the fast tier's git_head
  # (the commit this pass indexes — the checkout's own HEAD only says where
  # the last pass left it), the entry's bare clone, and who may move the
  # checkout: another tier's worker whose checkout it is. "-" stands for an empty field so `read` keeps the columns
  # aligned.
  IDENT=$(
    cd "$LOOM_ROOT" && ORG_ARG="$ORG_ARG" NS_ARG="$NS_ARG" "$PYTHON" - <<PYEOF
import asyncio, os
from server.core.ch import get_client
from server.settings import settings
async def m():
    c = get_client(); await c.connect()
    from server.code.store.index import CodeRepo
    from server.code.domain.index.repos import configured_repos
    from server.code.app.index.repo_registry import read_registry_or_exit
    await read_registry_or_exit("run_jvm_delta")
    repo = CodeRepo()
    org = os.environ.get("ORG_ARG") or settings.code_org
    ns = os.environ.get("NS_ARG") or settings.code_namespace
    wm = await repo.get_state(org, ns, "scip_commit_jvm")
    head = await repo.get_state(org, ns, "git_head")
    cfg = next((r for r in configured_repos() if r.org == org and r.namespace == ns), None)
    bare = os.path.abspath(cfg.git_dir or settings.code_git_dir) if cfg else ""
    producer = cfg.scip_producer if cfg else ""
    extras = tuple(cfg.scip_extra_producers) if cfg else ()
    if producer in ("go", "typescript", "python") and "jvm" not in extras:
        owner = producer  # its in-process worker moves this checkout
    elif cfg and not producer and not extras:
        owner = "none"  # nothing names a jvm tier: no producer, no extra, no build-file inference
    else:
        owner = "manual"
    print(org, ns, wm or "-", head or "-", bare or "-", owner)
    await c.disconnect()
asyncio.run(m())
PYEOF
  )
  read -r ORG NS BASE HEAD_SHA BARE OWNER <<<"$IDENT"
  [[ "$BASE" == "-" ]] && BASE=""
  if [[ "$OWNER" == "none" ]]; then
    echo ">> $NS: the entry names no jvm producer — no jvm tier"
    exit 0
  fi
  if [[ "$OWNER" != "manual" ]]; then
    echo ">> $NS: the checkout belongs to the $OWNER worker — skipping the jvm tier"
    exit 0
  fi
  if [[ "$HEAD_SHA" == "-" ]]; then
    echo ">> $NS: git_head not seeded — nothing to index yet"
    exit 0
  fi
  if [[ "$BASE" == "$HEAD_SHA" ]]; then
    echo ">> jvm tier current at $HEAD_SHA — nothing to do"
    exit 0
  fi
  # Bring the checkout to git_head. The bare clone is the fetch source the
  # workers use; when this host user cannot read it (it belongs to the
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
command -v "$SCIP_JAVA" >/dev/null || {
  echo "scip-java not found (SCIP_JAVA=$SCIP_JAVA)" >&2
  exit 2
}

# a window's base must be a commit here, or every module's window reads empty
if [[ -n "$BASE" && "$BASE" != "--full" ]]; then
  require_base "$BASE" "$CHECKOUT"
fi

# A window with no JVM change at all: every module would skip, and without a
# batch the watermark never reaches head — each pass would rebuild the root
# build and walk the modules again. The pass uploads one empty delta (the
# python tier's mechanism); the worker advances the watermark itself.
if [[ -n "$BASE" ]]; then
  (cd "$CHECKOUT" && window_files "$WORK" "$BASE" "$HEAD_SHA" '*.java' '*.scala' 'pom.xml')
  if [[ ! -s "$WORK/changed.txt" && ! -s "$WORK/deleted.txt" ]]; then
    echo ">> no jvm changes in $BASE..$HEAD_SHA — advancing watermark via empty delta"
    if [[ -n "${DELTA_OUT_DIR:-}" ]]; then exit 0; fi
    : >"$WORK/index.scip"
    convert_delta --index "$WORK/index.scip" --commit "$HEAD_SHA" --base "$BASE" \
      --changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt" \
      --source-root "$CHECKOUT" --producer scip-jvm
    exit 0
  fi
fi

if [[ -n "${MODULES:-}" ]]; then
  mapfile -t DIRS <<<"$MODULES"
else
  mapfile -t DIRS < <(cd "$CHECKOUT" && git_paths ls-files -- '**/pom.xml' 'pom.xml' | while IFS= read -r m; do dirname -- "$m"; done | sort -u)
fi

# The root build: sibling artifacts into the local repository (a module's
# scip-java build resolves them from there, not from the reactor), and the
# .semanticdb files wherever a pom declares the plugin. A tree without JVM
# sources skips it — every module below has nothing to index either.
if git_paths -C "$CHECKOUT" ls-files -- '*.java' '*.scala' | grep -q .; then
  if ! (cd "$CHECKOUT" && "$MAVEN" -B -ntp install -DskipTests >"$WORK/mvn.log" 2>&1); then
    echo "skip jvm: mvn failed: $(tail -1 "$WORK/mvn.log")" >&2
  fi
fi

run_module() {
  local dir=$1 work prefix
  work=$(mktemp -d)
  trap 'rm -rf "$work"' RETURN
  prefix=$dir
  [[ "$dir" == "." ]] && prefix=""
  # the module's own sources: its subtree minus the subtrees of the modules
  # nested under it — a reactor's root pom holds none of its modules' files
  local other excludes=() specs=()
  for other in "${DIRS[@]}"; do
    [[ "$other" == "$dir" || "$other" == "." ]] && continue
    if [[ "$dir" == "." || "$other" == "$dir/"* ]]; then
      excludes+=(":!:$other/")
    fi
  done
  if [[ "$dir" == "." ]]; then
    specs=('*.java' '*.scala')
  else
    specs=("$dir/*.java" "$dir/*.scala")
  fi
  local n
  n=$(cd "$CHECKOUT" && git_paths ls-files -- "${specs[@]}" "${excludes[@]}" | wc -l)
  if ((n < 1)); then
    echo "skip $dir (no JVM sources)"
    return 0
  fi
  local args=(--index "$work/index.scip" --commit "$HEAD_SHA" --producer scip-jvm
    --path-prefix "$prefix" --source-root "$CHECKOUT")
  local window=0
  if [[ "$BASE" == "--full" || -z "$BASE" ]]; then
    args+=(--full)
  else
    window=1
    # A window — the module's changed and deleted JVM files (and pom) between
    # BASE and HEAD, so the delta tombstones what the window removed
    (cd "$CHECKOUT" && window_files "$work" "$BASE" "$HEAD_SHA" \
      "${prefix:+$prefix/}*.java" "${prefix:+$prefix/}*.scala" "${prefix:+$prefix/}pom.xml")
    if [[ ! -s "$work/changed.txt" && ! -s "$work/deleted.txt" ]]; then
      echo "skip $dir (no JVM change in window)"
      return 0
    fi
    args+=(--base "$BASE" --changed-files "$work/changed.txt" --deleted-files "$work/deleted.txt")
  fi
  if ((window)) && [[ ! -s "$work/changed.txt" ]]; then
    : >"$work/index.scip" # only deletions: an empty Index, no producer run
  else
    # scip-java drives the module's own Maven build (its clean verify
    # re-runs the scala compile, so the .semanticdb files are in place
    # after it). Exiting 0 without writing the index is a Scala-only
    # module's norm.
    if ! (cd "$CHECKOUT/$dir" && "$SCIP_JAVA" index --build-tool=Maven \
      --output "$work/index.scip" >"$work/scip-java.log" 2>&1); then
      echo "skip $dir: scip-java failed: $(tail -1 "$work/scip-java.log")" >&2
    fi
    # The module's maven coordinate: what its Scala symbols carry (the
    # scip-java ones carry their own, from its run). Plain concatenation —
    # a backslash-escaped quote inside an f-string is a syntax error on
    # every Python the harness may run under, and the shell's single-quoted
    # string cannot carry a single quote.
    local coord pkg ver
    coord=$("$PYTHON" -c '
import sys, xml.etree.ElementTree as ET
ns = "{http://maven.apache.org/POM/4.0.0}"
try:
    root = ET.parse(sys.argv[1]).getroot()
    g = root.findtext(f"{ns}groupId") or root.findtext(f"{ns}parent/{ns}groupId") or ""
    a = root.findtext(f"{ns}artifactId") or ""
    v = root.findtext(f"{ns}version") or root.findtext(f"{ns}parent/{ns}version") or "0.0.0"
    print((g or "jvm") + ":" + (a or "index"), v)
except Exception:  # a malformed pom must not kill the module: the fallback stands
    print("jvm:index", "0.0.0")
' "$CHECKOUT/$dir/pom.xml" 2>/dev/null || true)
    [[ -n "$coord" ]] || coord="jvm:index 0.0.0"
    read -r pkg ver <<<"$coord"
    # the Scala documents join the scip-java ones in the module's index
    # (scip-java emits .java, the converter .scala: a path never both).
    # The converter runs from the module dir — find's paths are relative
    # to it, not to the checkout the script cd'd into.
    local semdir
    while IFS= read -r semdir; do
      if ! (cd "$CHECKOUT/$dir" && "$PYTHON" "$HARNESS_DIR/semanticdb_to_scip.py" \
        --sourceroot "$CHECKOUT" --semanticdb-dir "$semdir" \
        --package-name "$pkg" --package-version "$ver" \
        --out "$work/index.scip" --append-to "$work/index.scip" \
        >"$work/converter.log" 2>&1); then
        echo "skip $dir: semanticdb conversion failed: $(tail -1 "$work/converter.log")" >&2
      fi
    done < <(cd "$CHECKOUT/$dir" && find . -type d -path '*META-INF/semanticdb' | sort)
    if [[ ! -e "$work/index.scip" ]]; then
      echo "skip $dir: neither producer wrote an index" >&2
      return 0
    fi
  fi
  if [[ -n "${DELTA_OUT_DIR:-}" ]]; then
    out="$DELTA_OUT_DIR/${prefix//\//__}.json"
  else
    out=""
  fi
  # A module's delivery failure (a converter error, a refused upload, the
  # apply wait timing out) is that module's skip line — the loop goes on and
  # the pass exits nonzero at the end, the Go tier's xargs shape. Killing the
  # loop here would strand the un-started modules: the applied batches
  # already advanced the watermark to head.
  if ! DELTA_OUT="$out" convert_delta "${args[@]}" | tail -1; then
    echo "skip $dir: conversion failed" >&2
    DELIVERY_FAILED=1
    return 0
  fi
  echo "done $dir"
}

DELIVERY_FAILED=""
for dir in "${DIRS[@]}"; do
  run_module "$dir"
done
if [[ -n "$DELIVERY_FAILED" ]]; then
  exit 1
fi
