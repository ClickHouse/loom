#!/usr/bin/env bash
# JVM compiler-tier pass: one index for the whole checkout, one delta, one
# batch. Each `pom.xml` directory's scip-java output (scip-java drives a
# single module's Maven build — from a multi-module root it builds but writes
# no index) and each module's semanticdb-scalac documents merge into the pass
# index, the module's directory prefixed onto every document path, so the
# delta's paths are repository-relative like the parser tier's. The root
# `mvn install -DskipTests` puts sibling artifacts in the local repository
# where a module's build resolves them, and emits the .semanticdb files
# wherever a pom declares the plugin.
#
# One batch means the watermark advances only when the whole window applied —
# a partial application cannot strand an un-indexed module behind an advanced
# watermark — and any producer failure fails the pass before anything uploads
# (the python tier's model), so the next pass retries the whole window.
#
#   upload mode   run_jvm_delta.sh <checkout> <loom_url> [org] [namespace]
#   DELTA_OUT     DELTA_OUT=/path/delta.json run_jvm_delta.sh <checkout> <base|--full> <head>
#                 offline output: index, convert, write the JSON delta; no
#                 upload, no watermark read.
#
# The build commands (mvn, scip-java) run the repository's own build code:
# they never see LOOM_API_KEY — the writer credential stays with the
# uploader. A window with no JVM change uploads one empty delta (the
# watermark still advances); a module's missing semanticdb payloads (no
# plugin declared) are a skip line, Java-only indexing.
#
# Measured on a public Scala tree (Apache Spark's sql/catalyst module): 431
# files → 293,714 occurrences convert in ~3 s; a delta of 19,078 symbols and
# 126k call edges applies and answers code.symbol and code.callers.
#
# Every path list is NUL-separated (`git_paths`), so a name holding a
# newline or a tab is carried whole.
#
# Env: LOOM_API_KEY (writer; upload mode), SCIP_JAVA (the scip-java command:
#      a launcher on PATH or the release jar's), MAVEN (mvn), PYTHON (venv
#      python), MODULES (offline output only: a newline list of module dirs
#      to run instead of every pom.xml; the delta still covers the whole
#      window).
set -euo pipefail

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# as the workers do: no repack inside a fetch of the checkout
NO_GC=(-c gc.auto=0 -c maintenance.auto=false)

CHECKOUT=$(absolute_dir "${1:?checkout path}")
# The freshness check compares a fast-tier file's write time against the
# compiler tier's watermark. The watermark's time must be when the BUILD
# started, not when the delta applied: a file written while the build runs
# must read as stale.
INDEXED_AT=$(date +%s)
SCIP_JAVA=${SCIP_JAVA:-scip-java}
MAVEN=${MAVEN:-mvn}

if [[ -n "${DELTA_OUT:-}" ]]; then
  BASE=${2:?base sha or --full}
  [[ "$BASE" == "--full" ]] && BASE=""
  HEAD_SHA=${3:?head sha}
  LOOM_BASE_URL=""
  ORG=""
  NS=""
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
  # checkout: another tier's worker whose checkout it is. "-" stands for an
  # empty field so `read` keeps the columns aligned. An entry another Loom
  # instance indexes ends the read with a non-zero exit, and with it the
  # script: this host fetches and checks out nothing for it.
  IDENT=$(
    cd "$LOOM_ROOT" && ORG_ARG="$ORG_ARG" NS_ARG="$NS_ARG" "$PYTHON" - <<PYEOF
import asyncio, os
from server.core.ch import get_client
from server.settings import settings
async def m():
    c = get_client(); await c.connect()
    from server.code.store.index import CodeRepo
    from server.code.domain.index.repos import (
        INDEXED_ELSEWHERE,
        configured_repos,
        externally_indexed,
    )
    from server.code.app.index.repo_registry import read_registry_or_exit
    await read_registry_or_exit("run_jvm_delta")
    repo = CodeRepo()
    org = os.environ.get("ORG_ARG") or settings.code_org
    ns = os.environ.get("NS_ARG") or settings.code_namespace
    cfg = next((r for r in configured_repos() if r.org == org and r.namespace == ns), None)
    if externally_indexed(cfg):
        # this host holds no mirror and no checkout of it: stop before the script
        # reaches git, whatever head the entry's state still names
        raise SystemExit(
            f"run_jvm_delta: {cfg.label} {INDEXED_ELSEWHERE}: run it on that instance"
        )
    wm = await repo.get_state(org, ns, "scip_commit_jvm")
    head = await repo.get_state(org, ns, "git_head")
    bare = os.path.abspath(cfg.git_dir or settings.code_git_dir) if cfg else ""
    producer = cfg.scip_producer if cfg else ""
    extras = tuple(cfg.scip_extra_producers) if cfg else ()
    if "jvm" in extras or producer == "jvm":
        owner = "manual"  # an explicit jvm opt-in, whatever the primary tier is
    elif producer in ("go", "typescript", "python", "clang"):
        owner = producer  # its in-process worker moves this checkout
    else:
        owner = "none"  # no jvm opt-in: a producer inferred from the tree claims nothing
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
    env -u LOOM_API_KEY git -C "$CHECKOUT" "${NO_GC[@]}" fetch --quiet --recurse-submodules=no "$SOURCE" "$HEAD_SHA" \
      || env -u LOOM_API_KEY git -C "$CHECKOUT" "${NO_GC[@]}" fetch --quiet --recurse-submodules=no "$SOURCE"
  fi
  env -u LOOM_API_KEY git -C "$CHECKOUT" "${NO_GC[@]}" checkout --quiet --force "$HEAD_SHA"
fi
command -v "$SCIP_JAVA" >/dev/null || {
  echo "scip-java not found (SCIP_JAVA=$SCIP_JAVA)" >&2
  exit 2
}

# Maven and scip-java run the repository's own build code. Strip the
# uploader's environment down to what a JVM build needs — deployment
# credentials (the writer token was only one of them) stay with the uploader.
M2="$WORK/m2"
mkdir -p "$M2"

jvm_maven_opts() {
  local opts="${MAVEN_OPTS:-}"
  case "$opts" in
    *maven.repo.local*) printf '%s' "$opts" ;;
    *) printf '%s' "${opts:+$opts }-Dmaven.repo.local=$M2" ;;
  esac
}

# Every repository-controlled build step is a repository job (jvm_build.py):
# no worker of this deployment runs the harness inside one, so it honours
# LOOM_CODE_SANDBOX_REQUIRED itself when no sandbox is available.
run_build() {
  local cwd=$1 work=$2
  shift 2
  "${BUILD_ENV[@]}" "$PYTHON" "$HARNESS_DIR/jvm_build.py" \
    --cwd "$cwd" --checkout "$CHECKOUT" --writable "$WORK" --writable "$work" \
    --m2 "$M2" --timeout "${JVM_BUILD_TIMEOUT:-7200}" -- "$@"
}

# parent_dir <path>: the directory a repository path sits in, "." at the root.
parent_dir() {
  if [[ "$1" == */* ]]; then printf '%s' "${1%/*}"; else printf '.'; fi
}
BUILD_ENV=(
  env -i
  "PATH=$PATH"
  "HOME=${HOME:-/tmp}"
  "JAVA_HOME=${JAVA_HOME:-}"
  # Keep the operator's JVM flags, but make sure the local repository lives
  # in the pass's shared cache unless they explicitly named one. A non-empty
  # MAVEN_OPTS carrying only -Xmx is not an override. Trusted sandbox
  # configuration survives the allowlist; credentials do not.
  "MAVEN_OPTS=$(jvm_maven_opts)"
  "LANG=${LANG:-C}"
  "TMPDIR=${TMPDIR:-/tmp}"
)
for proxy_var in HTTP_PROXY HTTPS_PROXY NO_PROXY ALL_PROXY http_proxy https_proxy no_proxy all_proxy; do
  if [[ -n "${!proxy_var:-}" ]]; then
    BUILD_ENV+=("$proxy_var=${!proxy_var}")
  fi
done
# Trusted configuration, not a credential: resolve the EFFECTIVE sandbox
# settings in the full environment (LOOM_SETTINGS_FILE / LOOM_ENV_FILE / env
# vars all rank here) before clearing it. Forwarding only exported variables
# would lose a requirement an operator put in a settings file, and an
# unset boolean cannot be passed as an empty string (pydantic refuses it).
if ! "$PYTHON" "$HARNESS_DIR/jvm_settings.py" >"$WORK/settings.env" 2>"$WORK/settings.log"; then
  echo "jvm harness: cannot resolve the sandbox settings — refusing to build with an unverified environment: $(tail -1 "$WORK/settings.log")" >&2
  exit 1
fi
while IFS='=' read -r key value; do
  if [[ -n "$key" && "$key" == LOOM_CODE_SANDBOX_* ]]; then
    BUILD_ENV+=("$key=$value")
  fi
done <"$WORK/settings.env"

# A partial module selection cannot advance the repository-wide watermark:
# modules outside MODULES keep their changed sources unindexed at head. It is
# safe only for offline output, where the caller owns what it does with the
# delta.
if [[ -z "${DELTA_OUT:-}" && -n "${MODULES:-}" ]]; then
  echo "jvm harness: MODULES selects part of the tree — use DELTA_OUT for offline output, or omit it for an upload" >&2
  exit 2
fi

# a window's base must be a commit here, or the window reads empty
if [[ -n "$BASE" && "$BASE" != "--full" ]]; then
  require_base "$BASE" "$CHECKOUT"
fi

# A window with no JVM change at all: no module would contribute, and without
# a batch the watermark never reaches head — each pass would rebuild the root
# build again. The pass uploads one empty delta (the python tier's
# mechanism); the worker advances the watermark itself.
if [[ -n "$BASE" ]]; then
  (cd "$CHECKOUT" && window_files "$WORK" "$BASE" "$HEAD_SHA" '*.java' '*.scala' 'pom.xml' '**/pom.xml')
  if [[ ! -s "$WORK/changed.txt" && ! -s "$WORK/deleted.txt" ]]; then
    echo ">> no jvm changes in $BASE..$HEAD_SHA — advancing watermark via empty delta"
    if [[ -n "${DELTA_OUT:-}" ]]; then exit 0; fi
    : >"$WORK/index.scip"
    convert_delta --indexed-at "$INDEXED_AT" --index "$WORK/index.scip" --commit "$HEAD_SHA" --base "$BASE" \
      --changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt" \
      --source-root "$CHECKOUT" --producer scip-jvm --delta-version 3
    exit 0
  fi
  # A pom can change what the compiler emits from UNCHANGED sources —
  # declaring the semanticdb plugin is the common case. Expand the window to
  # every JVM source under a changed pom so those modules' rows are
  # re-emitted; otherwise an empty delta would advance the watermark past
  # sources whose rows never land.
  # A changed pom can invalidate rows for sources that remain — declaring
  # the semanticdb plugin is the common case. Expand to those sources.
  if grep -qzE '(^|/)pom\.xml$' "$WORK/changed.txt"; then
    grep -zE '(^|/)pom\.xml$' "$WORK/changed.txt" >"$WORK/changed_poms.txt"
    while IFS= read -r -d '' pom; do
      dir=$(parent_dir "$pom")
      if [[ "$dir" == "." ]]; then
        # the usual single-module layout: a root pom's compiler settings
        # affect every source, not none
        git_paths -C "$CHECKOUT" ls-files -z -- '*.java' '*.scala'
      else
        git_paths -C "$CHECKOUT" ls-files -z -- "$dir/*.java" "$dir/*.scala"
      fi
    done <"$WORK/changed_poms.txt" >>"$WORK/changed.txt"
    sort -zu "$WORK/changed.txt" -o "$WORK/changed.txt"
  fi
  # A DELETED pom leaves sources without compiler configuration — but a
  # nested module that still has its own pom is live. Retire only sources
  # that no surviving pom claims; rebuild the rest so their rows stay exact.
  if grep -qzE '(^|/)pom\.xml$' "$WORK/deleted.txt"; then
    git_paths -C "$CHECKOUT" ls-files -z -- 'pom.xml' '**/pom.xml' >"$WORK/live_poms.txt"
    LIVE_MODS=()
    while IFS= read -r -d '' m; do
      LIVE_MODS+=("$(parent_dir "$m")")
    done <"$WORK/live_poms.txt"
    grep -zE '(^|/)pom\.xml$' "$WORK/deleted.txt" >"$WORK/deleted_poms.txt"
    while IFS= read -r -d '' pom; do
      dir=$(parent_dir "$pom")
      if [[ "$dir" == "." ]]; then
        git_paths -C "$CHECKOUT" ls-files -z -- '*.java' '*.scala'
      else
        git_paths -C "$CHECKOUT" ls-files -z -- "$dir/*.java" "$dir/*.scala"
      fi
    done <"$WORK/deleted_poms.txt" >"$WORK/unclaimed.txt"
    while IFS= read -r -d '' src; do
      live=0
      for mod in "${LIVE_MODS[@]}"; do
        if [[ "$mod" != "." && "$src" == "$mod/"* ]]; then
          live=1
          break
        fi
      done
      if ((live)); then
        printf '%s\0' "$src" >>"$WORK/changed.txt" # still configured: rebuild
      else
        printf '%s\0' "$src" >>"$WORK/deleted.txt" # no pom left: retire
      fi
    done <"$WORK/unclaimed.txt"
    sort -zu "$WORK/changed.txt" -o "$WORK/changed.txt"
    sort -zu "$WORK/deleted.txt" -o "$WORK/deleted.txt"
  fi
  CHANGED_ARGS=(--changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt")
  # no changed file can yield a document (a docs file): a full rebuild's
  # output would be discarded by the filter. Deletions still tombstone; a
  # source-less window advances.
  if ! grep -qzE '\.(java|scala)$' "$WORK/changed.txt"; then
    if [[ -s "$WORK/deleted.txt" ]]; then
      echo ">> deletions only in $BASE..$HEAD_SHA — tombstones, no rebuild"
    else
      echo ">> no jvm source changes in $BASE..$HEAD_SHA — advancing watermark via empty delta"
      if [[ -n "${DELTA_OUT:-}" ]]; then exit 0; fi # the worker advances the watermark itself
    fi
    : >"$WORK/index.scip"
    convert_delta --indexed-at "$INDEXED_AT" --index "$WORK/index.scip" --commit "$HEAD_SHA" --base "$BASE" \
      --changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt" \
      --source-root "$CHECKOUT" --producer scip-jvm --delta-version 3
    exit 0
  fi
else
  echo ">> no scip_commit_jvm watermark — full jvm backfill"
  # a full run emits only the tracked JVM files: scip-java also indexes what
  # javac compiles out of untracked derived sources (target/generated-sources),
  # and those rows would land and never be re-emitted or tombstoned
  git_paths -C "$CHECKOUT" ls-files -z -- '*.java' '*.scala' >"$WORK/tracked.txt"
  : >"$WORK/deleted.txt" # the stray check reads the same two paths in both modes
  # A full run still retires rows: a Scala module whose plugin was removed
  # emits no payload, and its old compiler rows must not survive the pass.
  CHANGED_ARGS=(--changed-files "$WORK/tracked.txt" --deleted-files "$WORK/deleted.txt")
fi

# The root build: sibling artifacts into the local repository (a module's
# scip-java build resolves them from there, not from the reactor), and the
# .semanticdb files wherever a pom declares the plugin. A tree without JVM
# sources skips it — no module below has anything to index either.
git_paths -C "$CHECKOUT" ls-files -z -- '*.java' '*.scala' >"$WORK/jvm_files.txt"
jvm_files=$(path_count "$WORK/jvm_files.txt")
ROOT_BUILD_OK=1
if ((jvm_files > 0)); then
  # A reused checkout keeps target/ from the previous pass. If the plugin
  # was removed, a successful build emits no payload but the stale files
  # would still be converted and published at the new commit. Delete them
  # before the build: everything the scan finds is then fresh output.
  if ! find "$CHECKOUT" -type d -path '*META-INF/semanticdb' -print0 \
    >"$WORK/clean-list.txt" 2>"$WORK/clean.log"; then
    echo "jvm harness: cannot list stale payload directories: $(tail -1 "$WORK/clean.log")" >&2
    exit 1
  fi
  while IFS= read -r -d '' semdir; do
    rel=${semdir#"$CHECKOUT"/}
    # Only a build's own output under target/ is stale. A tracked fixture
    # (or a local edit) that happens to live under META-INF/semanticdb is
    # user data and must survive.
    if [[ "$rel" != *"/target/"* && "$rel" != target/* ]]; then
      continue
    fi
    if git_paths -C "$CHECKOUT" ls-files -z -- "$rel/" | grep -qz .; then
      continue
    fi
    if ! rm -rf -- "$semdir" 2>>"$WORK/clean.log"; then
      echo "jvm harness: cannot remove stale payload $rel — refusing to publish stale output" >&2
      exit 1
    fi
  done <"$WORK/clean-list.txt"
  if ! run_build "$CHECKOUT" "$WORK" "$MAVEN" -B -ntp install -DskipTests \
    >"$WORK/mvn.log" 2>&1; then
    echo "skip jvm: mvn failed: $(tail -1 "$WORK/mvn.log")" >&2
    ROOT_BUILD_OK=0
  fi
fi

# A module deleted with its last source is not in this list — its files ride
# the window's deletions, and the pass delta tombstones them.
if [[ -n "${MODULES:-}" ]]; then
  mapfile -t DIRS <<<"$MODULES"
else
  mapfile -d '' -t DIRS < <(
    git_paths -C "$CHECKOUT" ls-files -z -- '**/pom.xml' 'pom.xml' \
      | while IFS= read -r -d '' m; do printf '%s\0' "$(parent_dir "$m")"; done | sort -zu
  )
fi

INDEX="$WORK/index.scip"
FAIL=""

# One module's documents into the pass index. A producer failure fails the
# pass (nothing uploads; the next pass retries the whole window) — a partial
# upload would advance the watermark past an un-indexed module.
# The sources a module owns: its own tree minus the subtrees of modules
# nested under it. Used both for source counts and for retiring rows, so a
# parent can never tombstone a live child's sources.
module_sources() {
  local dir=$1 ext=$2 src other skip
  local specs=("$dir/*.$ext")
  [[ "$dir" == "." ]] && specs=("*.$ext")
  while IFS= read -r -d '' src; do
    skip=0
    # exclude sources claimed by a module nested STRICTLY under this one.
    # The root module excludes every other module's sources; a nested module
    # excludes only its own children — a child's own sources carry its
    # parent's prefix but must NOT be excluded, or their stale rows survive.
    for other in "${DIRS[@]}"; do
      [[ "$other" == "$dir" || "$other" == "." ]] && continue
      if [[ "$dir" == "." ]]; then
        [[ "$src" == "$other/"* ]] && {
          skip=1
          break
        }
      elif [[ "$other" == "$dir/"* && "$src" == "$other/"* ]]; then
        skip=1
        break
      fi
    done
    if ((skip == 0)); then printf '%s\0' "$src"; fi
  done < <(git_paths -C "$CHECKOUT" ls-files -z -- "${specs[@]}")
}

build_module() {
  local dir=$1 work prefix
  work=$(mktemp -d)
  trap 'rm -rf "$work"' RETURN
  prefix=$dir
  [[ "$dir" == "." ]] && prefix=""
  # The module's OWN sources: its subtree minus the subtrees of the modules
  # nested under it — a reactor's root pom holds none of its modules' files
  # (a root that counted them would build them twice: scip-java at the root
  # writes no index, and the Scala documents would merge unprefixed).
  local other excludes=() java_specs scala_specs
  for other in "${DIRS[@]}"; do
    [[ "$other" == "$dir" || "$other" == "." ]] && continue
    if [[ "$dir" == "." || "$other" == "$dir/"* ]]; then
      excludes+=(":!:$other/")
    fi
  done
  if [[ "$dir" == "." ]]; then
    java_specs=('*.java')
    scala_specs=('*.scala')
  else
    java_specs=("$dir/*.java")
    scala_specs=("$dir/*.scala")
  fi
  local n_java n_scala
  n_java=$(git_paths -C "$CHECKOUT" ls-files -z -- "${java_specs[@]}" "${excludes[@]}" | tr -cd '\0' | wc -c)
  n_scala=$(git_paths -C "$CHECKOUT" ls-files -z -- "${scala_specs[@]}" "${excludes[@]}" | tr -cd '\0' | wc -c)
  if ((n_java == 0 && n_scala == 0)); then
    echo "skip $dir (no JVM sources)"
    return 0
  fi
  # scip-java drives the module's own Maven build (its clean verify re-runs
  # the scala compile, so the .semanticdb files are in place after it). It
  # never sees the writer token. Exiting 0 without an index is a Scala-only
  # module's norm; a module with Java sources and no index is a failure.
  if ((n_java > 0)); then
    if run_build "$CHECKOUT/$dir" "$work" "$SCIP_JAVA" index --build-tool=Maven \
      --output "$work/mod.scip" >"$work/scip-java.log" 2>&1 \
      && [[ -e "$work/mod.scip" ]]; then
      if ! "$PYTHON" "$HARNESS_DIR/semanticdb_to_scip.py" \
        --sourceroot "$CHECKOUT" --out "$INDEX" --merge-from "$work/mod.scip" \
        --prefix "$prefix" >"$work/merge.log" 2>&1; then
        echo "fail $dir: index merge failed: $(tail -1 "$work/merge.log")" >&2
        FAIL=1
        return 0
      fi
    else
      echo "fail $dir: scip-java failed: $(tail -1 "$work/scip-java.log" 2>&1)" >&2
      FAIL=1
      return 0
    fi
  fi
  if ((n_scala > 0 && n_java == 0 && ROOT_BUILD_OK == 0)); then
    # the root build is this module's only payload producer, and it failed —
    # whatever sits in target may be stale from an earlier compile (found or
    # not). Failing holds the watermark; the next pass retries the window.
    echo "fail $dir: the root build failed and this Scala-only module's payloads cannot be refreshed" >&2
    FAIL=1
    return 0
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
  # The Scala documents join the module's scip-java ones in the pass index
  # (scip-java emits .java, the converter .scala: a path never comes from
  # both). No payloads where no pom declares the plugin: Java-only, a skip
  # line.
  local -a semdirs=()
  while IFS= read -r -d '' semdir; do
    semdirs+=("$semdir")
    echo "DEBUG collected semdir=$semdir" >&2
  done < <(
    # Only a build's own target/ output is a payload. A tracked fixture
    # under META-INF/semanticdb is repository data, not compiler output.
    cd "$CHECKOUT/$dir" && find . -type d -path '*META-INF/semanticdb' -print0 | sort -z \
      | grep -zE '(^|/)target/' \
      | while IFS= read -r -d '' cand; do
        skip=0
        # `find` starts in $CHECKOUT/$dir, so $cand is relative to that
        # module; DIRS entries are repository-relative. A child module's
        # directory relative to this module is the DIRS entry with the
        # current module's prefix removed.
        for other in "${DIRS[@]}"; do
          [[ "$other" == "$dir" || "$other" == "." ]] && continue
          local_rel=$other
          if [[ "$dir" != "." && "$other" == "$dir/"* ]]; then
            local_rel=${other#"$dir"/}
          elif [[ "$dir" != "." ]]; then
            continue # a sibling is outside this module's tree
          fi
          if [[ "$cand" == "./$local_rel/"* ]]; then
            skip=1
            break
          fi
        done
        if ((skip == 0)); then printf '%s\0' "$cand"; fi
      done
  )
  local semdir found=0
  echo "DEBUG converting: ${#semdirs[@]} semdirs" >&2
  for semdir in "${semdirs[@]}"; do
    echo "DEBUG converting semdir=$semdir" >&2
    found=1
    # File-level, not directory-level: a directory can hold a tracked fixture
    # beside fresh output. Skip each tracked payload file; convert the rest.
    local -a excludes=()
    while IFS= read -r -d '' tracked_file; do
      excludes+=(--exclude "$tracked_file")
    done < <(git_paths -C "$CHECKOUT" ls-files -z -- "$dir/${semdir#./}/")
    if ! (cd "$CHECKOUT/$dir" && "$PYTHON" "$HARNESS_DIR/semanticdb_to_scip.py" \
      --sourceroot "$CHECKOUT" --semanticdb-dir "$semdir" \
      --package-name "$pkg" --package-version "$ver" \
      --out "$INDEX" --prefix "$prefix" "${excludes[@]}" \
      >"$work/converter.log" 2>&1); then
      echo "fail $dir: semanticdb conversion failed: $(tail -1 "$work/converter.log")" >&2
      FAIL=1
      return 0
    fi
  done

  # A source with no emitted document must not keep last pass's compiler
  # row. Payload files are named after the module-relative source path, so
  # the difference between the module's own sources and the emitted paths
  # is exactly what to retire. Excluding nested modules keeps a parent from
  # tombstoning a live child; unrecognisable (synthetic) payload names are
  # left alone rather than guessed at.
  if ((n_scala > 0)); then
    echo "DEBUG retirement: n_scala=$n_scala found=$found semdirs=${#semdirs[@]}" >&2
    : >"$work/emitted.txt"
    for semdir in "${semdirs[@]}"; do
      (cd "$CHECKOUT/$dir" && find "$semdir" -name '*.semanticdb' -print0) 2>/dev/null \
        | while IFS= read -r -d '' f; do
          # A tracked payload was excluded from conversion, so it is not
          # "emitted" either: its source's old row must still retire.
          if git -C "$CHECKOUT" ls-files --error-unmatch -- "${dir:+$dir/}${f#./}" >/dev/null 2>&1; then
            continue
          fi
          rel=${f#*META-INF/semanticdb/}
          rel=${rel%.semanticdb}
          printf '%s\0' "$rel"
        done >>"$work/emitted.txt"
    done
    # retire when: nothing was emitted (the whole directory was tracked), or
    # the emitted paths are verifiable source paths.
    if [[ ! -s "$work/emitted.txt" ]] || grep -qz '\.scala$' "$work/emitted.txt" || ((found == 0)); then
      echo "DEBUG retiring: found=$found" >&2
      if ((found == 0)); then
        echo "skip $dir: no semanticdb payloads (is the plugin declared? Java-only)"
      fi
      echo "DEBUG sources:" >&2
      module_sources "$dir" scala >&2
      echo "DEBUG emitted:" >&2
      cat "$work/emitted.txt" >&2
      local -A emitted=()
      local e
      while IFS= read -r -d '' e; do emitted["$e"]=1; done <"$work/emitted.txt"
      while IFS= read -r -d '' src; do
        mod_src=$src
        [[ "$dir" != "." ]] && mod_src=${src#"$dir"/}
        echo "DEBUG check [$mod_src] in emitted?" >&2
        if [[ -z "${emitted["$mod_src"]+set}" ]]; then
          echo "DEBUG retire $src" >&2
          printf '%s\0' "$src" >>"$WORK/deleted.txt"
        fi
      done < <(module_sources "$dir" scala)
      sort -zu "$WORK/deleted.txt" -o "$WORK/deleted.txt"
    fi
  fi
}

for dir in "${DIRS[@]}"; do
  build_module "$dir"
done
if [[ -z "${MODULES:-}" ]] && ((jvm_files > 0)); then
  # every tracked JVM file must lie under a module's tree: a source outside
  # every pom (a stray, or a build the Maven harness does not index) would
  # be silently un-indexed while the watermark advances. MODULES names a
  # deliberate partial run and is exempt.
  declare -A gone=()
  while IFS= read -r -d '' f; do gone["$f"]=1; done <"$WORK/deleted.txt"
  strays=()
  while IFS= read -r -d '' f; do
    [[ -n "${gone["$f"]+set}" ]] && continue
    under=0
    for d in "${DIRS[@]}"; do
      if [[ "$d" == "." || "$f" == "$d/"* ]]; then
        under=1
        break
      fi
    done
    if ((under == 0)); then
      strays+=("$f")
    fi
  done <"$WORK/jvm_files.txt"
  if ((${#strays[@]} > 0)); then
    echo "jvm harness: JVM sources outside every module (${strays[0]} …) — no pom claims them" >&2
    exit 1
  fi
fi
if [[ -n "$FAIL" ]]; then
  echo "jvm harness: a module's producer failed — nothing uploaded, the window retries" >&2
  exit 1
fi
[[ -e "$INDEX" ]] || : >"$INDEX"

# upload mode addresses the entry the watermark was read for (ORG / NS)
convert_delta --indexed-at "$INDEXED_AT" --index "$INDEX" --commit "$HEAD_SHA" ${BASE:+--base "$BASE"} \
  "${CHANGED_ARGS[@]}" --source-root "$CHECKOUT" --producer scip-jvm --delta-version 3
