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
#                 when no TypeScript file changed and no manifest, lockfile,
#                 tsconfig or jsconfig asked for a reindex.
#
# scip-typescript has no per-file mode, so a named or discovered project is
# indexed as a whole. A delta still bounds the converted output with
# --changed-files, and only the projects that contain those files, or that lie below a
# changed package.json nearest to them, are indexed unless a shared config or lockfile
# changed, or a package's name or export targets did, or an added or deleted file moved
# the source an export resolves to, the paths rewrite's or, without it, that of a package
# linked in node_modules. A window
# that changes a manifest, lockfile, tsconfig or jsconfig of one project, or of a selected
# member, or a config a reference or a named project reads a
# project through, or one any of them
# extends, or an umbrella tsconfig the member list is read from (every member, then), or
# that moves such a source (every member too),
# converts the whole index instead, and lists as deleted each tracked file
# only the rebuilt projects could give the index that it no longer holds (one a
# tsconfig's `files` stopped naming), as a full run's apply retires one; another window
# lists so each file it changed (a `.ts` file added beside a `.tsx` one of its name takes
# that one out of an `include`), and rebuilds as changed each file of a deleted one's name
# beside it (deleting that `.ts` file gives the `.tsx` one back); a window that deletes a
# config a tsconfig still extends runs the indexer, which cannot load that tsconfig.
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
# The checkout needs node_modules (`pnpm install --frozen-lockfile --ignore-scripts` is
# enough), and `pnpm` on PATH for a pnpm workspace, `yarn` for any other `workspaces` root,
# and `yarn-modern` (scripts/install-code-toolchains.sh) instead when its `yarn.lock` is a
# modern lockfile. The first `yarn-modern` on PATH must be found through an absolute PATH
# entry: the harness runs inside the checkout, where a relative entry finds committed files.
set -euo pipefail

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

CHECKOUT=$(absolute_dir "${1:?checkout path}")
SCIP_TYPESCRIPT=${SCIP_TYPESCRIPT:-scip-typescript}
NODE_HEAP_MB=${NODE_HEAP_MB:-8192}
SCIP_TS_PATHS=${SCIP_TS_PATHS:-1}
# the window: every suffix compiler_tiers.SUFFIXES gives this tier, in upper or lower
# case as owns_path reads one, since the tier's watermark vouches for them
TS_GLOBS=('*.[tT][sS]' '*.[tT][sS][xX]' '*.[mM][tT][sS]' '*.[cC][tT][sS]'
  '*.[jJ][sS]' '*.[jJ][sS][xX]' '*.[mM][jJ][sS]' '*.[cC][jJ][sS]')

PROJECTS=()
UMBRELLA=()   # `filter --umbrella`: the members come from the root's references
DISCOVERED=() # `has-config --discovered`: the member list, empty or not, is discovery's
if [[ -n "${SCIP_TS_PROJECTS:-}" ]]; then
  read -r -a PROJECTS <<<"$SCIP_TS_PROJECTS"
  WORKSPACES=""   # every target below has a tsconfig; inference would write one into the tree
  SCIP_TS_PATHS=0 # the dist-export rewrite is for an unbuilt workspace, not named projects
else
  # The compiler reads the projects (scip-typescript ships it): a pass that cannot
  # read it stops here with that message, `set -e` and no member list to fall back on.
  "$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" discover --tree "$WORK/tree.json" "$CHECKOUT" \
    >"$WORK/discovered"
  DISCOVERED=(--discovered)
  if [[ -s "$WORK/discovered" ]]; then
    # umbrella root tsconfig: index member projects instead of loading the root.
    # One NUL-terminated path per record (a member directory may contain a space, a tab
    # or a newline, and none of them is a record break). SCIP_TS_PATHS stays as
    # configured: the rewrite lands in the config each member is indexed through, and in
    # an unbuilt workspace it resolves imports between members.
    mapfile -t -d '' PROJECTS <"$WORK/discovered"
    WORKSPACES=""
    UMBRELLA=(--umbrella)
  fi
fi
# Ownership uses the full discovered set, each member of it in the tree, even when a
# delta indexes a subset, so a root-level tsconfig cannot keep documents a more specific
# member owns.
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

# indexed_no_file <run> <status>: whether run <run> is confirmed empty, as
# scip-typescript 0.4.0 reports a process whose projects matched no input file:
# exit 1, no output, that report on stdout and nothing on stderr. A process that
# throws while indexing prints the same report, then its stack on stderr. A
# project whose tsconfig fails to load (an unknown option, an unresolvable
# extends) prints its diagnostics on stdout before the same report, so stdout
# must hold nothing else: that project has files the index would lose.
indexed_no_file() {
  local part="$WORK/index.part.$1"
  [[ "$2" == 1 && ! -e "$part.scip" && ! -s "$part.err" ]] \
    && grep -q '^[[:space:]]*error: no files got indexed\.' "$part.log" \
    && ! grep -qvE '^[[:space:]]*(error: no files got indexed\..*)?$' "$part.log"
}

# config_not_loaded <log>: whether an indexer's stdout holds a TypeScript diagnostic,
# which scip-typescript 0.4.0 prints there only for a project whose config does not
# load (an unknown option, an `extends` it cannot read). It indexes nothing of that
# project or its references, and still exits 0 once another project wrote a document.
config_not_loaded() {
  grep -qE '(^|\): )error TS[0-9]+: ' "$1"
}

# unloaded_run <run> <status>: whether run <run> failed on its config alone, as
# scip-typescript 0.4.0 reports a project whose config does not load: exit 1, no output,
# nothing on stderr, and a TypeScript diagnostic on stdout (`config_not_loaded`). A
# process that throws prints its stack on stderr, one killed exits past 128, and neither
# is read so. The config the indexer is handed throws on a JSON syntax error, its
# diagnostic in the stack on stderr, and reads as a crash; a config it extends is reported
# on stdout like any other diagnostic. A warning on stderr makes a run read as a crash
# too, such as the `UNDICI-EHPA` one node 22 prints where it takes a proxy from the
# environment: the indexer's stderr must hold none for such a run to move the pass on.
unloaded_run() {
  local part="$WORK/index.part.$1"
  [[ "$2" == 1 && ! -e "$part.scip" && ! -s "$part.err" ]] && config_not_loaded "$part.log"
}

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

# plan_field VAR WHAT: the next NUL-terminated field of the plan, read from this
# function's stdin. The plan's fields are paths, so nothing splits on whitespace: a
# member directory may hold a space, a tab or a newline. A plan cut mid-record is not a
# plan to index against, so it stops the pass instead of indexing a truncated target.
plan_field() {
  IFS= read -r -d '' "$1" || {
    echo ">> plan ends inside $2" >&2
    exit 1
  }
}

# index_workspace: scip-typescript over the checkout into $WORK/index.scip.
# Everything it writes into the tree (the tsconfig paths, a named project's
# tsconfig.scip.json and package.json stub) is undone on exit.
index_workspace() {
  local targets=() configs=() gone=() known_args=() proj tracked t
  # The merge, the plan and the retirement lists assign ownership over the members in
  # the tree: one whose config is gone compiles nothing and owns nothing, so a file it
  # named belongs to the member above it, and to the project whose compiler file list
  # holds it, which the filter selects with it and whose runs the merge keeps its document
  # from, or, with neither, to no member.
  for t in "${ALL_PROJECTS[@]}"; do
    if [[ -f "${t%/}" || -d "${t%/}" ]]; then
      known_args+=(--known-project "$t")
    fi
  done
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
      gone+=("$proj")
      continue
    }
    # A directory with no file tracked here or in a submodule has nothing the commit
    # holds to index; untracked files, such as a stub a killed pass left behind, can
    # keep it on disk.
    # The assignment stops the pass under set -e when git cannot read the checkout.
    tracked=$(git ls-files --recurse-submodules -- "$proj")
    if [[ -z "$tracked" ]]; then
      echo ">> project $proj has no tracked file — skipped" >&2
      continue
    fi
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
  local ws=() yarn_env=() modern_yarn lock
  [[ -n "$WORKSPACES" ]] && ws=("$WORKSPACES")
  # scip-typescript lists a yarn workspace by running `yarn`, and neither Yarn may run the
  # repository's own Yarn binary. Yarn classic refuses a tree pinning a modern Yarn, so a
  # modern lockfile is listed with the shipped `yarn-modern`, under an rc name taken from
  # WORK's random suffix, which the repository cannot commit.
  if [[ "$WORKSPACES" == --yarn-workspaces ]]; then
    yarn_env+=(YARN_IGNORE_PATH=1)
    # A regular yarn.lock that holds `__metadata:`; a link is listed as classic.
    lock="$CHECKOUT/yarn.lock"
    if [[ -f "$lock" && ! -L "$lock" ]] && grep -qF '__metadata:' "$lock"; then
      # Absolute: the link lives in WORK, and a relative entry resolves in the checkout.
      if ! modern_yarn=$(command -v yarn-modern) || [[ "$modern_yarn" != /* ]]; then
        echo ">> no yarn-modern on PATH, or the first one is not at an absolute path;" \
          "install it with sh scripts/install-code-toolchains.sh and put the absolute" \
          "path of \$LOOM_CODE_TOOLCHAIN_PREFIX/bin (by default var/code-toolchains/bin" \
          "in the Loom checkout) on PATH" >&2
        exit 1
      fi
      mkdir -p "$WORK/modern-yarn"
      ln -sf "$modern_yarn" "$WORK/modern-yarn/yarn"
      yarn_env+=(PATH="$WORK/modern-yarn:$PATH" YARN_RC_FILENAME=".loom-indexer-${WORK##*/}.yml")
      yarn_env+=(YARN_ENABLE_TELEMETRY=0)
    fi
  fi
  if [[ ${#targets[@]} -eq 0 ]]; then
    # No member list: a regular root tsconfig (or a pnpm/yarn workspace)
    # is indexed by invoking scip-typescript on the checkout with only the
    # workspace flags. A member list whose members were all skipped, or a
    # delta that selected none (only TypeScript files no member owns changed), still
    # writes an empty index: the root pass is what the list exists to avoid.
    if [[ ${#ALL_PROJECTS[@]} -eq 0 ]]; then
      local rc=0
      (
        # A subshell, not `env`: env would read a binary path holding `=` as a variable.
        [[ ${#yarn_env[@]} -eq 0 ]] || export "${yarn_env[@]}"
        NODE_OPTIONS="--max-old-space-size=$NODE_HEAP_MB" \
          "$SCIP_TYPESCRIPT" index "${ws[@]}" --output "$WORK/index.scip" >"$WORK/index.log"
      ) || rc=$?
      cat "$WORK/index.log" >&2
      ((rc == 0)) || exit "$rc"
      if config_not_loaded "$WORK/index.log"; then
        # One process indexed every project of the tree and left out one whose config
        # does not load. Nothing tells which tracked files the index lacks are that
        # project's, so each keeps its rows, marked stale, where the delta would retire
        # them (`--rebuilt-files` here, `gone_documents` on a full pass), and the other
        # projects move on. Unlike a failed member's files, none of them holds back a
        # file that refers to it: most were never indexed (`--failed-unless-indexed`).
        echo ">> a project's config did not load: the files the index lacks keep their" \
          "rows, marked stale" >&2
        git_paths ls-files -z -- "${TS_GLOBS[@]}" >"$WORK/unindexed.txt"
        CONVERT_ARGS+=(--failed-unless-indexed "$WORK/unindexed.txt")
      elif [[ "$CONFIG_ONLY_REBUILD" == "1" ]]; then
        # A config change rebuilt the whole tree: a tracked file the index holds no
        # document for is compiled by no build now, and the delta retires its rows.
        git_paths ls-files -z -- "${TS_GLOBS[@]}" >"$WORK/rebuilt.txt"
        CONVERT_ARGS+=(--rebuilt-files "$WORK/rebuilt.txt")
      elif [[ "$BASE" != "--full" ]]; then
        # So does a file the window changed: a `.ts` file added beside a `.tsx` one of its
        # name takes that one out of an `include`.
        CONVERT_ARGS+=(--rebuilt-files "$WORK/changed.txt")
      fi
    else
      : >"$WORK/index.scip"
      if [[ "$EVERY_MEMBER_REBUILT" == "1" ]]; then
        # A config change rebuilt every member and each was skipped: no build at the head
        # compiles a tracked file, so the delta retires the rows of each one itself, as a
        # rebuild of the whole tree does, and an upload, whose apply reads no live paths,
        # retires them too.
        git_paths ls-files -z -- "${TS_GLOBS[@]}" >"$WORK/rebuilt.txt"
        CONVERT_ARGS+=(--rebuilt-files "$WORK/rebuilt.txt")
      elif [[ ${#gone[@]} -gt 0 && "$BASE" != "--full" ]]; then
        # A rebuild of fewer members that skipped one because its config is gone lists, as
        # a rebuild of more does (below), the files no member in the tree owns
        # (`rebuilt_by`): such a member owns nothing, so a file only it named is compiled
        # by no build now, after a config change any such file, else one the window
        # changed. A file of a member skipped for no tracked file, or of one that did not
        # run, keeps its rows.
        local candidates="$WORK/changed.txt"
        if [[ "$CONFIG_ONLY_REBUILD" == "1" ]]; then
          git_paths ls-files -z -- "${TS_GLOBS[@]}" >"$WORK/candidates.txt"
          candidates="$WORK/candidates.txt"
        fi
        "$PYTHON" "$HARNESS_DIR/scip_merge_indexes.py" --output "$WORK/index.scip" \
          --checkout "$CHECKOUT" --tree "$WORK/tree.json" --paths "$candidates" \
          --rebuilt-paths "$WORK/rebuilt.txt" "${known_args[@]}" "$WORK/index.scip"
        CONVERT_ARGS+=(--rebuilt-files "$WORK/rebuilt.txt")
      fi
    fi
    return
  fi
  # One indexer process per project: scip-typescript shares its source-file
  # cache across every target of a process, so one process over the umbrella
  # keeps the heap growth of the root pass. It also indexes each referenced
  # project inside the process of every member that reaches it; the plan runs
  # each project of the closures once instead, a project with references
  # through a generated config without them, and gives the merge each run once
  # per member whose process would have indexed it, in that order. A project
  # whose documents the merge would drop for every such member does not run.
  #
  # A member whose indexer fails leaves the others: the files it would have given
  # the merge go to the converter as failed, so the server keeps their rows and
  # marks them stale. A member whose tsconfig references a sibling is no
  # exception: its run drops that reference into a generated config, so it reads
  # no sibling's document and the sibling's delta does not need its output. A
  # shared project of the closures — one no member owns, or one more than one
  # member's merge reads — is not one member's to lose, so its failure fails the
  # pass, unless its config does not load. With SCIP_STOP_ON_FAILED_DOCUMENT=1, or a
  # member killed by a signal, the pass fails too, and so does a pass whose every member
  # failed, unless each of them failed on a config that does not load (`unloaded_run`):
  # every pass fails such a run until the config changes, so the pass moves on with the
  # files of the project each such run emits marked stale, and those no error-free list
  # holds, as it does beside a member that ran.
  local kind run own excl arg i runs=() owns=() exclusive=() emitters=() parts=() merge_args=() rc
  local -a pair_run=() pair_member=() failed_runs=() run_ok=() unloaded_runs=()
  # The plan is a file of NUL-terminated fields, read here field by field: a member
  # directory is a path, and a tab in it is a byte of the name. A tab-separated plan cut
  # `packages/li<TAB>b` at the tab, the indexer ran `packages/li`, and the delta left
  # without a skip record for the member whose rows the worker then retired.
  "$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" plan "$CHECKOUT" --tree "$WORK/tree.json" \
    "${known_args[@]}" -- "${targets[@]}" >"$WORK/plan" || exit $?
  while IFS= read -r -d '' kind; do
    case "$kind" in
      config)
        plan_field run "a config record"
        on_exit "rm -f $(printf %q "$run")"
        ;;
      index)
        plan_field run "an index record"
        plan_field arg "an index record"
        plan_field own "an index record"
        plan_field excl "an index record"
        runs[run]=$arg
        owns[run]=$own
        exclusive[run]=$excl
        ;;
      emitter)
        # The project that actually emitted a run's documents, when a merge
        # pair follows another member's reference walk into it.
        plan_field run "an emitter record"
        plan_field arg "an emitter record"
        emitters[run]=$arg
        ;;
      merge)
        # One merge input per (run, member) pair: the merge keeps the documents
        # that member's own process would have indexed from that run.
        plan_field run "a merge record"
        plan_field arg "a merge record"
        pair_run+=("$run")
        pair_member+=("$arg")
        ;;
      *)
        echo ">> unknown plan record: $kind" >&2
        exit 1
        ;;
    esac
  done <"$WORK/plan"
  for run in "${!runs[@]}"; do
    rc=0
    NODE_OPTIONS="--max-old-space-size=$NODE_HEAP_MB" \
      "$SCIP_TYPESCRIPT" index "${ws[@]}" "${runs[run]}" --output "$WORK/index.part.$run.scip" \
      >"$WORK/index.part.$run.log" 2>"$WORK/index.part.$run.err" || rc=$?
    cat "$WORK/index.part.$run.log" "$WORK/index.part.$run.err" >&2
    if [[ $rc -eq 0 ]]; then
      run_ok[run]=1
      continue
    fi
    # A referenced project that matches no file was harmless inside a member's
    # process; alone it is an empty part, which the merge reads as empty. Which
    # members use the run says nothing about this: a member's own run that drops
    # its references can be empty the same way.
    if [[ "${owns[run]}" == 0 ]] && indexed_no_file "$run" "$rc"; then
      echo ">> ${runs[run]} indexed no file — read as empty" >&2
      run_ok[run]=1
      continue
    fi
    # A project no member owns, or one more than one member's merge reads: its
    # documents are another member's input too, so its failure is not one
    # member's to lose, unless its config does not load, which every pass fails alike.
    unloaded_run "$run" "$rc" && unloaded_runs[run]=1
    if [[ "${exclusive[run]}" == 0 && "${unloaded_runs[run]:-0}" == 0 ]]; then
      echo ">> scip-typescript failed on ${runs[run]} (exit $rc)" >&2
      exit "$rc"
    fi
    echo ">> ${runs[run]} failed (exit $rc)" >&2
    # Above 128 the indexer was killed by a signal (a V8 heap abort is 134, a
    # SIGKILL 137), not stopped by its sources: the pass fails, so the watermark
    # stays and the next pass retries the run. scip-typescript's own errors
    # (a tsconfig it cannot load, no file indexed) and an uncaught exception exit 1.
    [[ $rc -gt 128 ]] && exit "$rc"
    [[ "${SCIP_STOP_ON_FAILED_DOCUMENT:-0}" == "1" ]] && exit "$rc"
    failed_runs+=("$run")
  done
  # A member survives when one run its merge reads from succeeded. The partial
  # output of a failed run is not merged, so a killed process cannot write rows.
  # A yes/no question is asked of a boolean: a member directory is a path, and a
  # path flattened into a string and parsed back cannot answer it for every name.
  local any_survived=0 unloaded=$((${#failed_runs[@]} > 0))
  for i in "${!pair_run[@]}"; do
    if [[ "${run_ok[${pair_run[i]}]:-0}" == 1 ]]; then
      any_survived=1
      break
    fi
  done
  for run in "${failed_runs[@]}"; do
    [[ "${unloaded_runs[run]:-0}" == 1 ]] || unloaded=0
  done
  if [[ $any_survived == 0 && $unloaded == 0 ]]; then
    echo ">> every member failed — no delta" >&2
    exit 1
  fi
  if [[ $any_survived == 0 ]]; then
    echo ">> no rebuilt member's config loads: their files keep their rows, marked stale" >&2
  fi
  for i in "${!pair_run[@]}"; do
    case " ${failed_runs[*]} " in
      *" ${pair_run[i]} "*) continue ;;
    esac
    merge_args+=(--project "${pair_member[i]}")
    merge_args+=(--emitter "${emitters[${pair_run[i]}]:-${pair_member[i]}}")
    parts+=("$WORK/index.part.${pair_run[i]}.scip")
  done
  if [[ ${#parts[@]} -eq 0 ]]; then
    # every run failed on its config: a zero-byte file is an empty index, which the merge
    # reads as one part that holds no document
    : >"$WORK/index.part.none.scip"
    parts=("$WORK/index.part.none.scip")
  fi
  # The tracked files the merge sorts by owner, for a failed run or a config rebuild; in
  # another window the files it changed, the only ones its rebuild lists (below).
  # `-z`: a name holding a tab or a newline is C-quoted on a line list, and a quoted
  # line names no path, so the file would lose its record. NUL-separated, the raw bytes
  # reach the merge, which writes its lists back NUL-separated for the converter.
  if [[ ${#failed_runs[@]} -gt 0 || "$CONFIG_ONLY_REBUILD" == "1" ]]; then
    git_paths ls-files -z -- "${TS_GLOBS[@]}" >"$WORK/candidates.txt"
    merge_args+=(--paths "$WORK/candidates.txt")
  elif [[ "$BASE" != "--full" ]]; then
    merge_args+=(--paths "$WORK/changed.txt")
  fi
  if [[ ${#failed_runs[@]} -gt 0 ]]; then
    # Every file the project a failed run emits owns, wherever it lies: the converter
    # lists only the delta's own as skipped (`DeltaStream.tail`) and needs the rest to
    # know which references lost their definition. The plan names the project of a run
    # another member's walk reaches (`emitter`); a member's own run, a covered member's
    # among them, emits that member.
    # Keyed by the whole project: a newline-separated string cannot tell a member from
    # a line of another member's name.
    local -A failed_members=()
    local failed
    for i in "${!pair_run[@]}"; do
      case " ${failed_runs[*]} " in
        *" ${pair_run[i]} "*) ;;
        *) continue ;;
      esac
      failed=${emitters[${pair_run[i]}]:-${pair_member[i]}}
      [[ -n "${failed_members["$failed"]:-}" ]] && continue
      failed_members["$failed"]=1
      merge_args+=(--failed-project "$failed")
    done
    merge_args+=(--failed-paths "$WORK/failed.txt")
    CONVERT_ARGS+=(--failed-files "$WORK/failed.txt")
    # A failed run's config can give its project files its list at the head lacks, as an
    # `extends` it cannot read does: each tracked file no error-free list holds keeps its
    # rows, marked stale, where the index lacks it (`unlisted`), as in a pass with no
    # member list, and no rebuild retires one (`rebuilt_by`).
    merge_args+=(--unlisted-paths "$WORK/unlisted.txt")
    CONVERT_ARGS+=(--failed-unless-indexed "$WORK/unlisted.txt")
  fi
  if [[ "$BASE" != "--full" ]]; then
    # A window rebuilt the selected members whole: a file only those that did not fail
    # can give the merge (`rebuilt_by`), or one no member in the tree owns, and whose
    # document the merged index lacks, is compiled by no build now, and the delta retires
    # its rows, after a config change any such file, else one the window changed. A file
    # a member that did not run owns keeps them. A member skipped because its config is
    # gone owns nothing: a file it named is a member's above it, if one is, and the
    # project's whose compiler file list holds it, and else no member's, which the delta
    # retires itself, for an upload, whose apply reads no live paths, as in the worker's
    # full pass. A failed member's files stay skipped (`--failed-project`).
    for t in "${targets[@]}"; do
      merge_args+=(--rebuilt-project "$t")
    done
    merge_args+=(--rebuilt-paths "$WORK/rebuilt.txt")
    CONVERT_ARGS+=(--rebuilt-files "$WORK/rebuilt.txt")
  fi
  # Always merge so a member's run that followed project references also
  # drops documents it does not own.
  "$PYTHON" "$HARNESS_DIR/scip_merge_indexes.py" --output "$WORK/index.scip" \
    --checkout "$CHECKOUT" --tree "$WORK/tree.json" \
    "${merge_args[@]}" "${known_args[@]}" "${parts[@]}"
}

cd "$CHECKOUT"
CONVERT_ARGS=(--index "$WORK/index.scip" --commit "$HEAD_SHA")
# has_config: whether the window changes a config `scip_ts_projects.py has-config`
# counts, the configs every member reads included, adds or deletes a TypeScript file that
# can move a member an umbrella's include covers, or adds or deletes a file or changes a
# link that moves an alias the paths rewrite writes, or without it a file the compiler
# can resolve an entry of a package linked in node_modules to; or, with the rewrite or
# without it, a file an import a package's own files make by its name, or a `#` import,
# resolves to; a check that fails, rather than answering no, fails the run.
has_config() {
  local rc=0 projects=() rewrite=()
  ((${#ALL_PROJECTS[@]} == 0)) || projects=(-- "${ALL_PROJECTS[@]}")
  [[ "$SCIP_TS_PATHS" != "1" ]] || rewrite=(--workspace-paths)
  "$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" has-config --checkout "$CHECKOUT" \
    --tree "$WORK/tree.json" --base "$BASE" "${DISCOVERED[@]}" "${rewrite[@]}" \
    "${filter_args[@]}" "${projects[@]}" || rc=$?
  ((rc <= 1)) || exit "$rc"
  return "$rc"
}

CONFIG_ONLY_REBUILD=0
EVERY_MEMBER_REBUILT=0
if [[ "$BASE" != "--full" ]]; then
  require_base "$BASE"
  window_files "$WORK" "$BASE" "$HEAD_SHA" "${TS_GLOBS[@]}"
  git_paths diff --name-only -z --no-renames --diff-filter=A --end-of-options "$BASE" "$HEAD_SHA" \
    -- "${TS_GLOBS[@]}" >"$WORK/added.txt"
  if [[ -s "$WORK/deleted.txt" || -s "$WORK/added.txt" ]]; then
    # A deleted file gives an `include` back the files of its name beside it, which a
    # wildcard left out while it was there (`view.tsx` beside `view.ts`), and an added
    # one takes them out: the window rebuilds them as files it changed, so their rows
    # return, or go when no build compiles them, and a deletion alone does not skip the
    # indexer.
    git_paths ls-files -z -- "${TS_GLOBS[@]}" >"$WORK/tracked.txt"
    "$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" same-name --changed-file-list "$WORK/changed.txt" \
      --added-file-list "$WORK/added.txt" --deleted-file-list "$WORK/deleted.txt" \
      --tracked-file-list "$WORK/tracked.txt" >"$WORK/same-name.txt"
    cat "$WORK/same-name.txt" >>"$WORK/changed.txt"
  fi
  # The convert window is TypeScript-only; the project filter and the config test
  # also need shared configs and lockfiles, which can change how an import resolves.
  mkdir -p "$WORK/project-window"
  window_files "$WORK/project-window" "$BASE" "$HEAD_SHA"
  # The files of an added or deleted file's name select the projects whose file lists
  # hold them, as a changed file does: one a member lists from outside its directory,
  # `../shared/view.tsx` once `view.ts` is gone, is in no member's directory, and only
  # the run of the member listing it emits its document.
  if [[ -s "$WORK/same-name.txt" ]]; then
    cat "$WORK/same-name.txt" >>"$WORK/project-window/changed.txt"
  fi
  filter_args=()
  [[ -s "$WORK/project-window/changed.txt" ]] && filter_args+=(--changed-file-list "$WORK/project-window/changed.txt")
  [[ -s "$WORK/project-window/deleted.txt" ]] && filter_args+=(--deleted-file-list "$WORK/project-window/deleted.txt")
  if [[ ${#PROJECTS[@]} -eq 0 ]]; then
    # No member list (one project, or a pnpm or yarn workspace root): a tsconfig `paths`
    # alias, a manifest's `exports` or a lockfile can retarget an import of an unchanged
    # file, so a window that changes one, a config a reference or a named project reads,
    # or a config one of them extends, converts the whole index (deleting a config one
    # still extends fails the indexer), and so does one that adds or deletes a file the
    # paths rewrite, or without it the compiler through a link in node_modules, resolves
    # an export to, or changes a link on the way to one, or one an import a package's own
    # files make by its name, or a `#` import, resolves to.
    if has_config; then
      CONFIG_ONLY_REBUILD=1
    fi
  else
    # `--base`: a change to a config that was a hub at the base keeps every member too, as
    # does a window that moves a package's name or exports, which the compiler reads
    # through a workspace link in node_modules and the paths rewrite writes into every
    # member's config, or a file it adds or deletes or a link it changes that moves an
    # alias the rewrite writes, or without it a file the compiler can take for an entry of
    # a linked package; one that moves an import a package's own files make by its name,
    # or by a `#` import, keeps the members whose configs make it
    rewrite=()
    [[ "$SCIP_TS_PATHS" == "1" ]] && rewrite=(--workspace-paths)
    "$PYTHON" "$HARNESS_DIR/scip_ts_projects.py" filter --checkout "$CHECKOUT" --tree "$WORK/tree.json" \
      "${UMBRELLA[@]}" "${rewrite[@]}" --base "$BASE" "${filter_args[@]}" -- "${PROJECTS[@]}" >"$WORK/filtered"
    if [[ -s "$WORK/filtered" ]]; then
      mapfile -t -d '' PROJECTS <"$WORK/filtered"
    else
      # An empty filter is a real empty selection (e.g. a package.json nearest to no
      # member, or an unowned TypeScript file). Do not keep the full member set.
      PROJECTS=()
    fi
    # A package manifest, lockfile, tsconfig or jsconfig in a selected member (or the
    # package.json nearest above it, a shared root config, a config a reference names,
    # or a config one of them extends) can change resolution, and so can an explicit
    # member's own config whatever it is named: the selector rebuilds that member for
    # it, and a config-only window must convert what it reindexed.
    # Convert the full selected indexes; keep TypeScript deletions so removed files
    # still drop out of the compiler rows. An unowned config does not rebuild anyone.
    if [[ ${#PROJECTS[@]} -gt 0 ]] && has_config; then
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
      echo ">> mixed window with a config change — converting full indexes"
    else
      echo ">> config-only window — reindexing"
    fi
    CONVERT_ARGS+=(--base "$BASE")
    if [[ ${#PROJECTS[@]} -eq ${#ALL_PROJECTS[@]} ]]; then
      # Every discovered member was reindexed and converted, or the whole workspace
      # when there is no member list, so the pass sees the whole tier: the converter
      # marks the delta full and the worker retires documents a removed member no
      # longer emits (a failed member's files are listed as skipped, so its own rows
      # stay).
      CONVERT_ARGS+=(--full)
      EVERY_MEMBER_REBUILT=1
    fi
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
