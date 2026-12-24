#!/usr/bin/env bash
# Go compiler tier for a Go repository, one module or many: one scip-go
# run per `go.mod` directory, each converted with `--path-prefix <dir>` so the
# delta's paths are repository-relative (the parser tier's), then uploaded as
# its own batch (or written to DELTA_OUT_DIR/<dir>.json, each byte of <dir> outside
# `A-Za-z0-9._+@~-` written `%XX`, so `a/b` is `a%2Fb.json`, or past 241 bytes to
# `=<SHA-256 of <dir>>.json`; the root module, prefix "", to DELTA_OUT_DIR/.json). A
# module skipped with nothing to build leaves an empty `<name>.skip` there instead, and
# one whose `go mod download` or scip-go fails an empty `<name>.download` or
# `<name>.scip-go`.
#
#   upload mode    run_go_monorepo_delta.sh <checkout> <loom_url> <org> <namespace>
#                  (each module it runs in full, after a batch that deletes the Go
#                  files no module holds, when the checkout tracks any)
#   DELTA_OUT_DIR  DELTA_OUT_DIR=/path run_go_monorepo_delta.sh <checkout> --full <head>
#                  DELTA_OUT_DIR=/path run_go_monorepo_delta.sh <checkout> <base> <head>
#                  (per module, only the Go files the window
#                  changed or deleted, and its own under a go.mod the window
#                  deleted below it, or every document of a module whose own
#                  go.mod or go.sum it changed, or a go.work or go.work.sum in
#                  the module's directory or above it, or, for a module below
#                  a go.work the checkout holds, any go.mod or go.sum of the
#                  checkout, or the file one of those the module reads leads
#                  to where the checkout tracks it as a link; a module with
#                  none is skipped)
#
# Env: LOOM_API_KEY (writer; upload mode), SCIP_GO, PYTHON, GOFLAGS, MODULES_FILE
# (a NUL-separated list of module dirs to run instead of every go.mod; e.g. the ones
# a merge touched — the worker writes it, because a module directory is a path and a
# newline-joined variable cannot carry one that ends in a newline), MODULES (the same
# list newline-separated, for a human at a terminal), MIN_GO_FILES (build no module
# with fewer files of its own the Go toolchain compiles, exactly `.go` outside any vendor/
# tree and its nested modules: a full run skips one, and a window that reaches one only
# tombstones the Go files it deleted; default 1),
# JOBS (parallel scip-go runs; default 2 — budget ~4 GB RAM each: the Go compiler
# runs inside scip-go), EXCLUDE_GENERATED (default 1: drop generated documents). A module whose
# `go mod download` fails is logged and skipped, never fatal to the run.
# Measured: a 425-file module → 5,461 symbols and
# 37,909 edges in 5 min on 2 cores.
set -euo pipefail

# shellcheck source=lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"

CHECKOUT=$(absolute_dir "${1:?checkout path}")
SCIP_GO=${SCIP_GO:-scip-go}
JOBS=${JOBS:-2}
MIN_GO_FILES=${MIN_GO_FILES:-1}
unset DELTA_OUT # one delta per module: DELTA_OUT_DIR names where they go

if [[ -n "${DELTA_OUT_DIR:-}" ]]; then
  BASE=${2:?base sha or --full}
  HEAD_SHA=${3:?head sha}
  LOOM_BASE_URL=""
  ORG=""
  NS=""
  mkdir -p "$DELTA_OUT_DIR"
else
  LOOM_BASE_URL=${2:?loom url}
  ORG=${3:-}
  NS=${4:-}
  BASE=""
  HEAD_SHA=$(git -C "$CHECKOUT" rev-parse HEAD)
  : "${LOOM_API_KEY:?LOOM_API_KEY (writer token) is required in upload mode}"
fi
command -v "$SCIP_GO" >/dev/null || {
  echo "scip-go not found (SCIP_GO=$SCIP_GO)" >&2
  exit 2
}

# a window's base must be a commit here, or every module's window reads empty
if [[ -n "$BASE" && "$BASE" != "--full" ]]; then
  require_base "$BASE" "$CHECKOUT"
fi

# A go.mod or go.sum the checkout tracks as a link (`go.mod` to `module.txt`) changes
# when what it leads to does, with no change of its own path: LINKED_MODULE_FILES names a
# NUL-separated list of them, which a module below a go.work, reading every one, reads
# through (`run_module`), or is empty. Read as none, a failed listing would leave such a
# module's files as the base built them.
LINKED_MODULE_FILES=""
if [[ -n "$BASE" && "$BASE" != "--full" ]]; then
  (cd "$CHECKOUT" && git ls-files -s -z -- go.mod '**/go.mod' go.sum '**/go.sum') \
    >"$WORK/module_files.txt" || {
    echo "git ls-files of the checkout's module files failed" >&2
    exit 1
  }
  : >"$WORK/linked_module_files.txt"
  # `<mode> <object> <stage>`, a tab, then the path; a link's mode is 120000
  while IFS= read -r -d '' record; do
    if [[ "$record" == "120000 "* ]]; then
      printf '%s\0' "${record#*$'\t'}" >>"$WORK/linked_module_files.txt"
    fi
  done <"$WORK/module_files.txt"
  [[ ! -s "$WORK/linked_module_files.txt" ]] || LINKED_MODULE_FILES=$WORK/linked_module_files.txt
fi

# A module directory is a path: it may end in a newline, and `$(dirname ...)` would
# strip it, so the `cd` would miss and the module would be skipped while the worker
# advanced the watermark without its delta. `${m%/*}` keeps every byte; a module at the
# checkout root has no separator and is `.`, as dirname spells it. Upload mode lists every
# module whatever the run selects: it retires the Go files none of them holds (below).
TRACKED=()
if [[ -z "${MODULES_FILE:-}${MODULES:-}" || -z "${DELTA_OUT_DIR:-}" ]]; then
  # Read as no module, a failed listing would run the checkout as one root module.
  (cd "$CHECKOUT" && git_paths ls-files -z -- '**/go.mod' 'go.mod') >"$WORK/go_mods.txt" || {
    echo "git ls-files of the checkout's go.mod files failed" >&2
    exit 1
  }
  # `mapfile` from a process substitution succeeds whatever the pipeline exits with, so the
  # list goes through a file whose pipeline's status is checked.
  while IFS= read -r -d '' m; do
    case "$m" in
      */*) printf '%s\0' "${m%/*}" ;;
      *) printf '%s\0' . ;;
    esac
  done <"$WORK/go_mods.txt" | sort -zu >"$WORK/modules.txt" || {
    echo "listing the checkout's modules failed" >&2
    exit 1
  }
  mapfile -t -d '' TRACKED <"$WORK/modules.txt"
fi
if [[ -n "${MODULES_FILE:-}" ]]; then
  [[ -r "$MODULES_FILE" ]] || {
    echo "MODULES_FILE is not readable: $MODULES_FILE" >&2
    exit 2
  }
  mapfile -t -d '' DIRS <"$MODULES_FILE"
elif [[ -n "${MODULES:-}" ]]; then
  mapfile -t DIRS <<<"$MODULES"
else
  DIRS=("${TRACKED[@]}")
fi

# A module directory is written to the harness output as a token that holds only
# `A-Za-z0-9._/+@~-` and `%XX` bytes: a space, a colon, a quote, a newline or any other byte
# in the name is `%` and two hex digits. No directory can then spell a line break or part
# of the `<dir>: ... failed` framing, and the worker reads the bytes back exactly.
dir_token() {
  local LC_ALL=C s=$1 out='' c i
  for ((i = 0; i < ${#s}; i++)); do
    c=${s:i:1}
    case $c in
      [A-Za-z0-9._/+@~-]) out+=$c ;;
      *)
        printf -v c '%%%02X' "'$c"
        out+=$c
        ;;
    esac
  done
  printf '%s' "$out"
}

# literal_pathspec <var> <text>: set <var> to <text> as a Git pathspec spells it to match
# character for character ahead of a glob: `\`, `*`, `?`, `[` and `]` are pattern syntax,
# and a leading `:` opens pathspec magic, so each takes a backslash. It assigns rather
# than prints, since a command substitution would strip a trailing newline.
literal_pathspec() {
  local LC_ALL=C s=$2 out='' c i
  for ((i = 0; i < ${#s}; i++)); do
    c=${s:i:1}
    case $c in
      [][\\*?:]) out+="\\$c" ;;
      *) out+=$c ;;
    esac
  done
  printf -v "$1" '%s' "$out"
}

# link_reads <path>: print, NUL-terminated, the checkout-relative names a read of the link
# <path> passes: each link on the way and the file it ends at, walked a name at a time as
# the kernel walks them, a link's target read from the directory that holds the link (as
# `scip_go_delta._link_reads` walks them). Fails where the walk leaves the checkout (an
# absolute target, a `..` past its root), passes more than 40 links, passes a name that
# is no directory before another name or ends at no file, and where it passes a
# directory the base holds as no directory: `a/go.mod` leading to
# `config/../module.txt` reads `v1/module.txt` while `a/config` links to `../v1/dir`, and
# `a/module.txt` once a directory replaces that link. A pathspec of the directory would
# match each file below it, so one read of the base's tree asks for every directory on
# the way.
link_reads() {
  local rest=$1 at="" name step target hops=0 dirs=() kinds expected
  while [[ -n "$rest" ]]; do
    name=${rest%%/*}
    if [[ "$rest" == */* ]]; then rest=${rest#*/}; else rest=""; fi
    case $name in
      "" | .) continue ;;
      ..)
        [[ -n "$at" ]] || return 1
        if [[ "$at" == */* ]]; then at=${at%/*}; else at=""; fi
        continue
        ;;
    esac
    step=${at:+$at/}$name
    if [[ -n "$rest" && ! -L "$CHECKOUT/$step" ]]; then
      # a name before another one is a directory, or the kernel's walk fails there; the
      # base's read below names each on a line of its own
      [[ -d "$CHECKOUT/$step" && "$step" != *$'\n'* ]] || return 1
      dirs+=("$BASE:$step")
    fi
    if [[ -L "$CHECKOUT/$step" ]]; then
      printf '%s\0' "$step"
      ((++hops <= 40)) || return 1
      # the sentinel keeps a target's own trailing newlines, which $(...) strips
      target=$(readlink -- "$CHECKOUT/$step" && printf x) || return 1
      target=${target%$'\n'x}
      [[ "$target" != /* ]] || return 1
      rest=$target${rest:+/$rest}
      continue
    fi
    at=$step
  done
  [[ -n "$at" && -f "$CHECKOUT/$at" ]] || return 1
  if ((${#dirs[@]})); then
    kinds=$(printf '%s\n' "${dirs[@]}" | git -C "$CHECKOUT" cat-file --batch-check='%(objecttype)') \
      || return 1
    expected=$(printf 'tree\n%.0s' "${dirs[@]}")
    [[ "$kinds" == "$expected" ]] || return 1
  fi
  printf '%s\0' "$at"
}

# output_name <var> <prefix>: set <var> to the name, without its suffix, of the module's
# files in DELTA_OUT_DIR: its token with `/` as `%2F` too, which reads back as this
# directory alone. Past 241 bytes the converter's `.<name>.json.partial` would not fit a
# file name (255): then `=` and the directory's SHA-256, which no token spells, and which
# the worker reads back against the run's modules.
output_name() {
  local token
  token=$(dir_token "$2")
  token=${token//\//%2F}
  if ((${#token} > 241)); then
    token="=$(printf '%s' "$2" | sha256sum | cut -c1-64)" || return 1
  fi
  printf -v "$1" '%s' "$token"
}

# nothing_to_build <dir> <prefix> <why>: say the module is skipped with nothing to build,
# and in DELTA_OUT_DIR leave an empty `<name>.skip`, from which the worker reads it as
# accounted for: the output it reads holds only the job's last MiB.
nothing_to_build() {
  echo "skip $(dir_token "$1") ($3)"
  [[ -n "${DELTA_OUT_DIR:-}" ]] || return 0
  local name
  output_name name "$2" && : >"$DELTA_OUT_DIR/$name.skip"
}

# module_failed <dir> <prefix> <step> <log>: say the module's <step> (`go mod download` or
# `scip-go`) failed, with the last line of <log>, and in DELTA_OUT_DIR leave an empty
# `<name>.download` or `<name>.scip-go`, from which the worker counts the failure when
# the job's last MiB, the output it reads, no longer holds the line.
module_failed() {
  echo "skip $(dir_token "$1"): $3 failed: $(tail -1 "$4")" >&2
  [[ -n "${DELTA_OUT_DIR:-}" ]] || return 0
  local name
  output_name name "$2" && : >"$DELTA_OUT_DIR/$name.${3##* }"
}

# handed_on <dir> <prefix> <work>: add to <work>/changed.txt, repository-relative, the
# module's own Go files (<work>/go_files.txt, as its own-file count lists them) under each
# go.mod the window deleted below it. That module's files now build in this one, against its go.mod,
# with their edges read anew, so they run as changed files do (the worker's `_handed_on`);
# one under a module nested in this one is that module's. The own files are filtered here,
# not listed again under each directory: an exclude pathspec is matched past the common
# prefix of the others, so `:!:*/vendor/*` beside `svc/*.go` leaves `svc/vendor/` in.
# Fails when git cannot diff the window.
handed_on() {
  local dir=$1 prefix=$2 work=$3 spec removed r f
  literal_pathspec spec "$prefix"
  (cd "$CHECKOUT" && git_paths diff --no-ext-diff --no-textconv --name-only -z --no-renames --diff-filter=D \
    --end-of-options "$BASE" "$HEAD_SHA" -- "${prefix:+$spec/}*/go.mod") >"$work/removed.txt" || {
    echo "$(dir_token "$dir"): git diff of its removed modules failed" >&2
    return 1
  }
  mapfile -t -d '' removed <"$work/removed.txt"
  ((${#removed[@]})) || return 0
  for r in "${!removed[@]}"; do
    f=${removed[r]#"$prefix/"}
    removed[r]=${f%go.mod}
  done
  while IFS= read -r -d '' f; do
    for r in "${removed[@]}"; do
      if [[ "$f" == "$r"* ]]; then
        printf '%s\0' "${prefix:+$prefix/}$f"
        break
      fi
    done
  done <"$work/go_files.txt" >>"$work/changed.txt"
}

run_module() {
  # an xargs child: without these a failed conversion would pass as `tail`'s exit
  set -o pipefail
  local dir=$1 work
  work=$(mktemp -d)
  trap 'rm -rf "$work"' RETURN
  local n nested
  # The module's own files the Go toolchain compiles (exactly `.go`), outside any vendor/
  # tree and the nested modules, each a module of its own: a module with fewer than
  # MIN_GO_FILES of them is not built. Read as none, a failed listing would skip the
  # module while the worker ends its marks and its retry.
  (cd "$CHECKOUT/$dir" && git_paths ls-files -z -- '*/go.mod') >"$work/nested.txt" || {
    echo "$(dir_token "$dir"): git ls-files of its nested modules failed" >&2
    return 1
  }
  mapfile -t -d '' nested <"$work/nested.txt"
  nested=("${nested[@]%/go.mod}")
  nested=("${nested[@]/#/:(exclude,literal)}")
  (cd "$CHECKOUT/$dir" && git_paths ls-files -z -- '*.go' ':!:vendor/*' ':!:*/vendor/*' "${nested[@]}") >"$work/go_files.txt" || {
    echo "$(dir_token "$dir"): git ls-files of its Go files failed" >&2
    return 1
  }
  n=$(path_count "$work/go_files.txt") || {
    echo "$(dir_token "$dir"): counting its Go files failed" >&2
    return 1
  }
  local prefix=$dir
  [[ "$dir" == "." ]] && prefix=""
  # The converter reads each package's clause from the tree so a
  # monorepo module's symbols are spelled the way the fast tier spells them
  local args=(--index "$work/index.scip" --commit "$HEAD_SHA" --producer scip-go
    --path-prefix "$prefix" --source-root "$CHECKOUT" --source-root-is-checkout)
  [[ "${EXCLUDE_GENERATED:-1}" == "1" ]] && args+=(--exclude-generated)
  local window=0 every=0
  if [[ "$BASE" == "--full" || -z "$BASE" ]]; then
    if ((n < MIN_GO_FILES)); then
      nothing_to_build "$dir" "$prefix" "$n go files"
      return
    fi
    args+=(--full)
  else
    window=1
    # A window — the module's changed and deleted Go files
    # between BASE and HEAD (repository-relative; the converter strips the
    # prefix), so the delta tombstones what the window removed. The suffix matches in
    # upper or lower case, as compiler_tiers.owns_path reads it; the module's directory
    # exactly, whatever characters it holds.
    local spec rc=0
    literal_pathspec spec "$prefix"
    # Read as no change, a failed diff would skip the module while the worker moves past it.
    (cd "$CHECKOUT" && window_files "$work" "$BASE" "$HEAD_SHA" "${prefix:+$spec/}*.[gG][oO]") || {
      echo "$(dir_token "$dir"): git diff of its window failed" >&2
      return 1
    }
    handed_on "$dir" "$prefix" "$work" || return 1
    # A changed go.mod or go.sum can move any edge of the module (a dependency's version
    # or API) with no Go file changed, and so can a go.work or go.work.sum in its
    # directory or one above it: go reads the first go.work it finds from the module's
    # directory up, and the workspace's modules and replace directives can retarget any
    # import. In a workspace, MVS runs over the requirements of every module the go.work
    # uses and applies their replace directives workspace-wide, and a go.work can use a
    # module outside its directory (`use ../b`), so below a go.work the checkout holds there
    # a go.mod or go.sum anywhere can move them too: no go.work is read, as the server's
    # marks read none. The worker runs the module for each: the module builds and its delta
    # holds every document. One of those it reads that is a link changes when what it leads
    # to does, with no change of its own path, so each name its read passes counts too
    # (`link_reads`), and where the read leaves the checkout the module builds whole.
    local manifests=("${prefix:+$spec/}go.mod" "${prefix:+$spec/}go.sum") up=$prefix up_spec
    local links=() more=() unread=0 f name
    for f in go.mod go.sum; do
      if [[ -L "$CHECKOUT/${prefix:+$prefix/}$f" ]]; then links+=("${prefix:+$prefix/}$f"); fi
    done
    while :; do
      literal_pathspec up_spec "$up"
      manifests+=("${up:+$up_spec/}go.work" "${up:+$up_spec/}go.work.sum")
      for f in go.work go.work.sum; do
        if [[ -L "$CHECKOUT/${up:+$up/}$f" ]]; then links+=("${up:+$up/}$f"); fi
      done
      if [[ -f "$CHECKOUT/${up:+$up/}go.work" ]]; then
        manifests+=(go.mod go.sum '*/go.mod' '*/go.sum')
        if [[ -n "$LINKED_MODULE_FILES" ]]; then
          mapfile -t -d '' more <"$LINKED_MODULE_FILES"
          links+=("${more[@]}")
        fi
      fi
      [[ -n "$up" ]] || break
      case $up in
        */*) up=${up%/*} ;;
        *) up="" ;;
      esac
    done
    for f in "${links[@]}"; do
      if ! link_reads "$f" >"$work/link_reads.txt"; then
        unread=1
        break
      fi
      while IFS= read -r -d '' name; do
        literal_pathspec name "$name"
        manifests+=("$name")
      done <"$work/link_reads.txt"
    done
    ((unread)) || git -C "$CHECKOUT" diff --no-ext-diff --no-textconv --quiet --end-of-options "$BASE" "$HEAD_SHA" -- \
      "${manifests[@]}" || rc=$?
    if ((unread || rc == 1)); then
      every=1
    elif ((rc != 0)); then
      echo "$(dir_token "$dir"): git diff of its module files failed (exit $rc)" >&2
      return 1
    elif [[ ! -s "$work/changed.txt" && ! -s "$work/deleted.txt" ]]; then
      nothing_to_build "$dir" "$prefix" "no Go change in window"
      return
    fi
    args+=(--base "$BASE" --deleted-files "$work/deleted.txt")
    ((every)) || args+=(--changed-files "$work/changed.txt")
  fi
  # A module the window reaches with too few files the toolchain compiles to build (one
  # holding only `.GO` files, or whose last Go file the window deleted) is not built: its
  # delta, like that of a window of only deletions, tombstones what the window deleted.
  if ((window && n < MIN_GO_FILES)) || { ((window && !every)) && [[ ! -s "$work/changed.txt" ]]; }; then
    : >"$work/index.scip" # an empty Index, no `go mod download` or scip-go run
  elif ! (cd "$CHECKOUT/$dir" && go mod download >"$work/download.log" 2>&1); then
    module_failed "$dir" "$prefix" "go mod download" "$work/download.log"
    return
  elif ! (cd "$CHECKOUT/$dir" && "$SCIP_GO" --output "$work/index.scip" >"$work/scip-go.log" 2>&1); then
    module_failed "$dir" "$prefix" scip-go "$work/scip-go.log"
    return
  fi
  if [[ -n "${DELTA_OUT_DIR:-}" ]]; then
    local name
    output_name name "$prefix" || return 1
    DELTA_OUT="$DELTA_OUT_DIR/$name.json" convert_delta "${args[@]}" | tail -1 || return 1
  else
    convert_delta "${args[@]}" | tail -1 || return 1
  fi
  echo "done $(dir_token "$dir")"
}

# retire_unowned: upload a delta from an empty index that deletes each Go file the
# checkout tracks (the suffix in upper or lower case, as compiler_tiers.owns_path reads
# it) that no module holds, with no `go.mod` in its directory or above it, as when a
# change removed the `go.mod` above it. No build compiles such a file, and a module's
# batch lists only its own files, so the rows the removed module's build wrote would read
# as current once a batch moves the watermark. The worker retires such files itself
# (`scip_go_delta._runs`), so DELTA_OUT_DIR mode writes no such delta.
retire_unowned() {
  local m n outside=()
  for m in "${TRACKED[@]}"; do
    [[ "$m" == "." ]] && return 0 # the root module holds every file
    outside+=(":(exclude,literal)$m")
  done
  (cd "$CHECKOUT" && git_paths ls-files -z -- '*.[gG][oO]' "${outside[@]}") >"$WORK/unowned.txt" || {
    echo "git ls-files of the Go files no module holds failed" >&2
    return 1
  }
  [[ -s "$WORK/unowned.txt" ]] || return 0
  : >"$WORK/unowned.scip"
  convert_delta --index "$WORK/unowned.scip" --commit "$HEAD_SHA" --producer scip-go \
    --deleted-files "$WORK/unowned.txt" | tail -1 || return 1
  n=$(path_count "$WORK/unowned.txt") || {
    echo "counting the Go files no module holds failed" >&2
    return 1
  }
  echo "retired $n Go files no module holds"
}
# First, so it applies before the modules' batches move the watermark, and a failed upload
# of it fails the run before any of them.
if [[ -z "${DELTA_OUT_DIR:-}" ]]; then
  retire_unowned || exit 1
fi

export -f run_module dir_token literal_pathspec link_reads output_name nothing_to_build \
  module_failed handed_on git_paths path_count window_files convert_delta
export CHECKOUT SCIP_GO PYTHON HARNESS_DIR HEAD_SHA BASE LOOM_BASE_URL ORG NS MIN_GO_FILES DELTA_OUT_DIR LOOM_API_KEY EXCLUDE_GENERATED LINKED_MODULE_FILES
# no module: printf would hand xargs one empty name, which runs the checkout as the root
((${#DIRS[@]})) || exit 0
printf '%s\0' "${DIRS[@]}" | xargs -0 -P "$JOBS" -I{} bash -c 'run_module "$@"' _ {}
