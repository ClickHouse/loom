#!/usr/bin/env bash
# JVM compiler-tier pass: one index for the whole checkout, one delta, one
# batch. Each `pom.xml` directory's scip-java output (scip-java drives a
# single module's Maven build — from a multi-module root it builds but writes
# no index) and each module's semanticdb-scalac documents merge into the pass
# index, the module's directory prefixed onto every document path, so the
# delta's paths are repository-relative like the parser tier's. The root
# `mvn install -DskipTests` puts sibling artifacts in the local repository
# where a module's build resolves them, and emits the .semanticdb files
# wherever a pom declares the plugin. Every build runs in a worktree of the
# indexed commit under the pass's temp dir, never in the checkout.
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
# Every path list is NUL-separated (`git_paths`), so a name holding a
# newline or a tab is carried whole.
#
# Env: LOOM_API_KEY (writer; upload mode), SCIP_JAVA (the scip-java command:
#      a launcher on PATH or the release jar's), MAVEN (mvn), PYTHON (venv
#      python), MODULES (offline output only: a newline list of module dirs
#      to run instead of every pom.xml; the delta still covers the whole
#      window), JVM_BUILD_TIMEOUT (the seconds each Maven or scip-java job
#      may run, default 7200).
set -euo pipefail

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# as the workers do: no repack inside a fetch of the checkout
NO_GC=(-c gc.auto=0 -c maintenance.auto=false)

CHECKOUT=$(absolute_dir "${1:?checkout path}")
# An offline delta carries no indexed_at: its watermark, if it ever applies,
# takes the apply time.
INDEXED_AT=0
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
  # (the commit this pass indexes — the checkout's own HEAD says nothing
  # about it), the entry's bare clone, whether the entry names `jvm` as its
  # producer or an extra one (an entry that does not gets no pass), and when
  # the fast tier reached git_head, on the clock of
  # the server process that wrote the fast tier's rows (the one that also
  # stamps code_files.created_at). That time is the delta's indexed_at, which
  # the apply writes as the watermark's time: a file the fast tier rewrites
  # for a later commit while the build runs reads as stale against it. Each
  # field ends in a NUL, so a name or path holding a space stays one field and
  # an empty field keeps its place. An entry another Loom instance indexes
  # ends the read with a non-zero exit, and with it the script: this host
  # fetches nothing for it.
  (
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
    from server.code.domain.index.state import written_at
    state = await repo.all_state(org, ns)
    wm = (state.get("scip_commit_jvm") or {}).get("value")
    head = (state.get("git_head") or {}).get("value")
    indexed_at = written_at(state.get("git_head")) if head else 0
    bare = os.path.abspath(cfg.git_dir or settings.code_git_dir) if cfg else ""
    producer = cfg.scip_producer if cfg else ""
    extras = tuple(cfg.scip_extra_producers) if cfg else ()
    # only an explicit jvm opt-in, whatever the primary tier is: no build file infers it
    tier = "jvm" if producer == "jvm" or "jvm" in extras else ""
    print(org, ns, wm or "", head or "", bare, tier, indexed_at, sep="\0", end="\0")
    await c.disconnect()
asyncio.run(m())
PYEOF
  ) >"$WORK/identity"
  mapfile -d '' -t IDENT <"$WORK/identity"
  ORG=${IDENT[0]} NS=${IDENT[1]} BASE=${IDENT[2]} HEAD_SHA=${IDENT[3]}
  BARE=${IDENT[4]} TIER=${IDENT[5]} INDEXED_AT=${IDENT[6]}
  if [[ "$TIER" != "jvm" ]]; then
    echo ">> $NS: the entry names no jvm producer — no jvm tier"
    exit 0
  fi
  if [[ -z "$HEAD_SHA" ]]; then
    echo ">> $NS: git_head not seeded — nothing to index yet"
    exit 0
  fi
  if [[ "$BASE" == "$HEAD_SHA" ]]; then
    echo ">> jvm tier current at $HEAD_SHA — nothing to do"
    exit 0
  fi
  # Fetch git_head into the checkout's repository, where the pass's worktree
  # takes it from; the checkout itself is never moved. The bare clone is the
  # fetch source the workers use; when this host user cannot read it (it
  # belongs to the server's uid), the checkout's own origin serves the same
  # commits.
  if ! git -C "$CHECKOUT" cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null; then
    SOURCE=origin
    if [[ -n "$BARE" ]] && git -C "$BARE" rev-parse --git-dir >/dev/null 2>&1; then
      SOURCE=$BARE
    fi
    # a remote that refuses a bare-SHA want still serves it through its branches
    env -u LOOM_API_KEY git -C "$CHECKOUT" "${NO_GC[@]}" fetch --quiet --recurse-submodules=no "$SOURCE" "$HEAD_SHA" \
      || env -u LOOM_API_KEY git -C "$CHECKOUT" "${NO_GC[@]}" fetch --quiet --recurse-submodules=no "$SOURCE"
  fi
fi
command -v "$SCIP_JAVA" >/dev/null || {
  echo "scip-java not found (SCIP_JAVA=$SCIP_JAVA)" >&2
  exit 2
}

# Every build in the pass installs into one local repository: the root build
# publishes sibling artifacts there for module builds to resolve.
M2="$WORK/m2"
mkdir -p "$M2"

# run_build <cwd> <work> <command...>: one repository-controlled build step
# (mvn, scip-java) as a repository job (jvm_build.py). No worker of this
# deployment runs the harness inside one, so the helper honours
# LOOM_CODE_SANDBOX_REQUIRED itself. It runs from the Loom root in this
# script's environment, so the deployment's settings resolve as the identity
# read's do; the build sees only the helper's allowlist of that environment.
# Inside the sandbox only the tree, <work> and the Maven cache are writable to
# it, so the pass's lists and index stay out of its reach. A host without the
# sandbox, and without LOOM_CODE_SANDBOX_REQUIRED, runs it as a plain child
# process of this user.
run_build() {
  local cwd=$1 work=$2
  shift 2
  (cd "$LOOM_ROOT" && "$PYTHON" "$HARNESS_DIR/jvm_build.py" \
    --cwd "$cwd" --checkout "$TREE" --readonly "$GIT_COMMON" --writable "$work" \
    --m2 "$M2" --timeout "${JVM_BUILD_TIMEOUT:-7200}" -- "$@")
}

# parent_dir <path>: the directory a repository path sits in, "." at the root.
parent_dir() {
  if [[ "$1" == */* ]]; then printf '%s' "${1%/*}"; else printf '.'; fi
}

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

if ! git -C "$CHECKOUT" cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null; then
  echo "jvm harness: commit $HEAD_SHA is not in $CHECKOUT" >&2
  exit 2
fi

# head_files <pathspec...>: HEAD_SHA's files that match, as git_paths lists
# them, read from the commit before any worktree exists: a diff from the empty
# tree takes the same pathspecs as ls-files.
EMPTY_TREE=$(git -C "$CHECKOUT" hash-object -t tree /dev/null)
head_files() {
  git_paths -C "$CHECKOUT" diff --name-only -z --no-renames --end-of-options \
    "$EMPTY_TREE" "$HEAD_SHA" -- "$@"
}

# A window with no JVM change at all: no module would contribute, and without
# a batch the watermark never reaches head — each pass would rebuild the root
# build again. An upload carries one empty delta (the python tier's
# mechanism), whose apply moves the watermark; offline output writes none.
# The window and its exits read the two commits alone: a pass that builds
# nothing checks nothing out.
if [[ -n "$BASE" ]]; then
  (cd "$CHECKOUT" && window_files "$WORK" "$BASE" "$HEAD_SHA" '*.java' '*.scala' 'pom.xml' '**/pom.xml')
  if [[ ! -s "$WORK/changed.txt" && ! -s "$WORK/deleted.txt" ]]; then
    echo ">> no jvm changes in $BASE..$HEAD_SHA — advancing watermark via empty delta"
    if [[ -n "${DELTA_OUT:-}" ]]; then exit 0; fi
    : >"$WORK/index.scip"
    convert_delta --indexed-at "$INDEXED_AT" --index "$WORK/index.scip" --commit "$HEAD_SHA" --base "$BASE" \
      --changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt" --producer scip-jvm
    exit 0
  fi
  # A pom can change what the compiler emits from UNCHANGED sources —
  # declaring the semanticdb plugin is the common case. Expand the window to
  # every JVM source under a changed pom so those modules' rows are
  # re-emitted; otherwise an empty delta would advance the watermark past
  # sources whose rows never land.
  if grep -qzE '(^|/)pom\.xml$' "$WORK/changed.txt"; then
    grep -zE '(^|/)pom\.xml$' "$WORK/changed.txt" >"$WORK/changed_poms.txt"
    while IFS= read -r -d '' pom; do
      dir=$(parent_dir "$pom")
      if [[ "$dir" == "." ]]; then
        # the usual single-module layout: a root pom's compiler settings
        # affect every source, not none
        head_files '*.java' '*.scala'
      else
        head_files "$dir/*.java" "$dir/*.scala"
      fi
    done <"$WORK/changed_poms.txt" >>"$WORK/changed.txt"
    sort -zu "$WORK/changed.txt" -o "$WORK/changed.txt"
  fi
  # A DELETED pom leaves sources without compiler configuration — but a
  # module nested under it that still has its own pom is live. Retire the
  # sources no such module claims; rebuild the rest so their rows stay exact.
  # A surviving parent above the deleted pom does not claim them: its own
  # build compiles its source directories, not a former child's.
  if grep -qzE '(^|/)pom\.xml$' "$WORK/deleted.txt"; then
    head_files 'pom.xml' '**/pom.xml' >"$WORK/live_poms.txt"
    LIVE_MODS=()
    while IFS= read -r -d '' m; do
      LIVE_MODS+=("$(parent_dir "$m")")
    done <"$WORK/live_poms.txt"
    grep -zE '(^|/)pom\.xml$' "$WORK/deleted.txt" >"$WORK/deleted_poms.txt"
    while IFS= read -r -d '' pom; do
      dir=$(parent_dir "$pom")
      if [[ "$dir" == "." ]]; then
        head_files '*.java' '*.scala'
      else
        head_files "$dir/*.java" "$dir/*.scala"
      fi
    done <"$WORK/deleted_poms.txt" >"$WORK/unclaimed.txt"
    while IFS= read -r -d '' src; do
      live=0
      for mod in "${LIVE_MODS[@]}"; do
        if [[ "$mod" != "." && "$src" == "$mod/"* && ("$dir" == "." || "$mod" == "$dir/"*) ]]; then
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
  CHANGE_LIST=$WORK/changed.txt
  # no changed file can yield a document (a docs file): a full rebuild's
  # output would be discarded by the filter. Deletions still tombstone; a
  # source-less window advances.
  if ! grep -qzE '\.(java|scala)$' "$WORK/changed.txt"; then
    if [[ -s "$WORK/deleted.txt" ]]; then
      echo ">> deletions only in $BASE..$HEAD_SHA — tombstones, no rebuild"
    else
      echo ">> no jvm source changes in $BASE..$HEAD_SHA — advancing watermark via empty delta"
      # offline output: no delta, and nothing advances
      if [[ -n "${DELTA_OUT:-}" ]]; then exit 0; fi
    fi
    : >"$WORK/index.scip"
    convert_delta --indexed-at "$INDEXED_AT" --index "$WORK/index.scip" --commit "$HEAD_SHA" --base "$BASE" \
      --changed-files "$WORK/changed.txt" --deleted-files "$WORK/deleted.txt" --producer scip-jvm
    exit 0
  fi
else
  echo ">> no scip_commit_jvm watermark — full jvm backfill"
  # a full run emits only the tracked JVM files: scip-java also indexes what
  # javac compiles out of untracked derived sources (target/generated-sources),
  # and those rows would land and never be re-emitted or tombstoned
  head_files '*.java' '*.scala' >"$WORK/tracked.txt"
  : >"$WORK/deleted.txt" # the stray check reads the same two paths in both modes
  # A full run still retires rows: a Scala module whose plugin was removed
  # emits no payload, and its old compiler rows must not survive the pass.
  CHANGE_LIST=$WORK/tracked.txt
fi

# The pass builds a worktree of HEAD_SHA under WORK, never the checkout
# itself. Every source compiles from scratch there, so each payload a scan
# finds is this pass's output: a reused checkout's target/ keeps the payloads
# of an earlier build, which a build that emits none for a file (the plugin
# removed, an incremental compile that skipped it) would leave behind to be
# published at this commit. The checkout keeps its tracked files, its local
# edits and its build output: the harness deletes nothing in it.
TREE="$WORK/tree"
env -u LOOM_API_KEY git -C "$CHECKOUT" "${NO_GC[@]}" worktree add --quiet --detach "$TREE" "$HEAD_SHA"
on_exit "git -C $(printf '%q' "$CHECKOUT") worktree remove --force $(printf '%q' "$TREE") >/dev/null 2>&1"
# The worktree's metadata lives in the checkout's repository: a build reads it
# (a plugin that records the commit) and never writes it.
GIT_COMMON=$(cd "$CHECKOUT" && cd "$(git rev-parse --git-common-dir)" && pwd)

# The root build: sibling artifacts into the local repository (a module's
# scip-java build resolves them from there, not from the reactor), and the
# .semanticdb files wherever a pom declares the plugin. A tree without JVM
# sources skips it — no module below has anything to index either.
git_paths -C "$TREE" ls-files -z -- '*.java' '*.scala' >"$WORK/jvm_files.txt"
jvm_files=$(path_count "$WORK/jvm_files.txt")
ROOT_BUILD_OK=1
if ((jvm_files > 0)); then
  if ! run_build "$TREE" "$(mktemp -d)" "$MAVEN" -B -ntp install -DskipTests \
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
    git_paths -C "$TREE" ls-files -z -- '**/pom.xml' 'pom.xml' \
      | while IFS= read -r -d '' m; do printf '%s\0' "$(parent_dir "$m")"; done | sort -zu
  )
fi

INDEX="$WORK/index.scip"
FAIL=""
# Each conversion writes its own part of the pass index, and one merge at the
# end reads every part once: a path a later part holds wins.
PARTS="$WORK/index.d"
mkdir -p "$PARTS"
PART_N=0
# new_part: the next part's path, into PART.
new_part() {
  PART_N=$((PART_N + 1))
  PART=$(printf '%s/%06d.scip' "$PARTS" "$PART_N")
}

# module_sources <dir> <ext>: the module's own <ext> sources, NUL-separated: its
# subtree minus the subtrees of the modules nested under it (for the root,
# every other module's). A reactor's root pom holds none of its modules' files
# (a root that counted them would build them twice: scip-java at the root
# writes no index, and the Scala documents would merge unprefixed), and a
# parent never tombstones a live child's sources.
module_sources() {
  local dir=$1 ext=$2 other specs
  specs=("$dir/*.$ext")
  [[ "$dir" == "." ]] && specs=("*.$ext")
  for other in "${DIRS[@]}"; do
    [[ "$other" == "$dir" || "$other" == "." ]] && continue
    if [[ "$dir" == "." || "$other" == "$dir/"* ]]; then
      specs+=(":!:$other/")
    fi
  done
  git_paths -C "$TREE" ls-files -z -- "${specs[@]}"
}

# One module's documents into the pass index. A producer failure fails the
# pass (nothing uploads; the next pass retries the whole window) — a partial
# upload would advance the watermark past an un-indexed module.
build_module() {
  local dir=$1 work prefix
  work=$(mktemp -d)
  # A RETURN trap stays set once the function returns, where `work` is unset:
  # it clears itself.
  trap 'rm -rf "$work"; trap - RETURN' RETURN
  prefix=$dir
  [[ "$dir" == "." ]] && prefix=""
  local n_java n_scala
  n_java=$(module_sources "$dir" java | tr -cd '\0' | wc -c)
  n_scala=$(module_sources "$dir" scala | tr -cd '\0' | wc -c)
  if ((n_java == 0 && n_scala == 0)); then
    echo "skip $dir (no JVM sources)"
    return 0
  fi
  # scip-java drives the module's own Maven build (its clean verify re-runs
  # the scala compile, so the .semanticdb files are in place after it). It
  # never sees the writer token. Exiting 0 without an index is a Scala-only
  # module's norm; a module with Java sources and no index is a failure.
  if ((n_java > 0)); then
    if run_build "$TREE/$dir" "$work" "$SCIP_JAVA" index --build-tool=Maven \
      --output "$work/mod.scip" >"$work/scip-java.log" 2>&1 \
      && [[ -e "$work/mod.scip" ]]; then
      new_part
      if ! "$PYTHON" "$HARNESS_DIR/semanticdb_to_scip.py" \
        --sourceroot "$TREE" --out "$PART" --merge-from "$work/mod.scip" \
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
    # the root build is this module's only payload producer, and it failed:
    # the payloads it left, if any, cover part of the module. Failing holds
    # the watermark; the next pass retries the window.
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
' "$TREE/$dir/pom.xml" 2>/dev/null || true)
  [[ -n "$coord" ]] || coord="jvm:index 0.0.0"
  read -r pkg ver <<<"$coord"
  # The Scala documents join the module's scip-java ones in the pass index
  # (scip-java emits .java, the converter .scala: a path never comes from
  # both). No payloads where no pom declares the plugin: Java-only, a skip
  # line.
  local semdir tracked_file
  local -a semdirs=()
  while IFS= read -r -d '' semdir; do
    semdirs+=("$semdir")
  done < <(
    # Only a build's own target/ output is a payload. A tracked fixture
    # under META-INF/semanticdb is repository data, not compiler output.
    cd "$TREE/$dir" && find . -type d -path '*META-INF/semanticdb' -print0 | sort -z \
      | grep -zE '(^|/)target/' \
      | while IFS= read -r -d '' cand; do
        skip=0
        # `find` starts in $TREE/$dir, so $cand is relative to that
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
  # File-level, not directory-level: a directory can hold a tracked fixture
  # beside fresh output. Each tracked payload file is skipped, here and in the
  # retirement below; the rest convert.
  local -A tracked=()
  for semdir in "${semdirs[@]}"; do
    local -a excludes=()
    while IFS= read -r -d '' tracked_file; do
      tracked["$tracked_file"]=1
      excludes+=(--exclude "$TREE/$tracked_file")
    done < <(git_paths -C "$TREE" ls-files -z -- "$dir/${semdir#./}/")
    new_part
    if ! (cd "$TREE/$dir" && "$PYTHON" "$HARNESS_DIR/semanticdb_to_scip.py" \
      --sourceroot "$TREE" --semanticdb-dir "$semdir" \
      --package-name "$pkg" --package-version "$ver" \
      --out "$PART" --prefix "$prefix" "${excludes[@]}" \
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
    : >"$work/emitted.txt"
    for semdir in "${semdirs[@]}"; do
      (cd "$TREE/$dir" && find "$semdir" -name '*.semanticdb' -print0) 2>/dev/null \
        | while IFS= read -r -d '' f; do
          # A tracked payload was excluded from conversion, so it is not
          # "emitted" either: its source's old row must still retire.
          rel=${f#./}
          [[ "$dir" != "." ]] && rel=$dir/$rel
          [[ -n "${tracked["$rel"]+set}" ]] && continue
          rel=${f#*META-INF/semanticdb/}
          rel=${rel%.semanticdb}
          printf '%s\0' "$rel"
        done >>"$work/emitted.txt"
    done
    # retire when: nothing was emitted (the whole directory was tracked), or
    # the emitted paths are verifiable source paths.
    if [[ ! -s "$work/emitted.txt" ]] || grep -qz '\.scala$' "$work/emitted.txt"; then
      if ((${#semdirs[@]} == 0)); then
        echo "skip $dir: no semanticdb payloads (is the plugin declared? Java-only)"
      fi
      local -A emitted=()
      local e
      while IFS= read -r -d '' e; do emitted["$e"]=1; done <"$work/emitted.txt"
      while IFS= read -r -d '' src; do
        mod_src=$src
        [[ "$dir" != "." ]] && mod_src=${src#"$dir"/}
        if [[ -z "${emitted["$mod_src"]+set}" ]]; then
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
PART_FILES=("$PARTS"/*.scip)
if [[ -e "${PART_FILES[0]}" ]]; then
  MERGE_ARGS=()
  for part in "${PART_FILES[@]}"; do MERGE_ARGS+=(--merge-from "$part"); done
  if ! "$PYTHON" "$HARNESS_DIR/semanticdb_to_scip.py" --sourceroot "$TREE" --out "$INDEX" \
    --paths-out "$WORK/indexed.txt" "${MERGE_ARGS[@]}" >"$WORK/merge.log" 2>&1; then
    echo "jvm harness: the pass index merge failed: $(tail -1 "$WORK/merge.log")" >&2
    exit 1
  fi
else
  : >"$INDEX"
  : >"$WORK/indexed.txt"
fi

# A Java source of the pass's change list that the pass index holds no
# document for retires, whatever kept it out of every module's compile (its
# pom deleted under a surviving parent, compiler <excludes>, a moved source
# directory): its earlier compiler rows would otherwise read as current. The
# apply tombstones only the compiler tier's rows of a deleted path; the fast
# tier's stay. A failed module never gets here: the pass exited above. A
# MODULES run builds part of the tree, so the rest of its window has no
# document by design.
if [[ -z "${MODULES:-}" ]]; then
  LC_ALL=C comm -z -23 <(grep -zE '\.java$' "$CHANGE_LIST" | LC_ALL=C sort -zu) \
    <(LC_ALL=C sort -zu "$WORK/indexed.txt") >>"$WORK/deleted.txt"
  sort -zu "$WORK/deleted.txt" -o "$WORK/deleted.txt"
fi

# upload mode addresses the entry the watermark was read for (ORG / NS)
convert_delta --indexed-at "$INDEXED_AT" --index "$INDEX" --commit "$HEAD_SHA" ${BASE:+--base "$BASE"} \
  --changed-files "$CHANGE_LIST" --deleted-files "$WORK/deleted.txt" \
  --source-root "$TREE" --producer scip-jvm
