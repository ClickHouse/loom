# shellcheck shell=bash
# Sourced by the run_*_delta.sh harnesses: the steps every compiler tier shares.
# Indexing is each tier's own; converting and delivering the delta is here.
#
# Sets HARNESS_DIR, LOOM_ROOT, PYTHON (default python3; the converter needs
# protobuf, so point it at a venv python) and WORK, a temp dir removed on exit.

HARNESS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC2034 # read by the harnesses that source this file
LOOM_ROOT="$(cd "$HARNESS_DIR/../.." && pwd)"
PYTHON=${PYTHON:-python3}
# Beside the delta when the caller names one: its directory is mounted writable in
# the sandbox and sized for an index, which the sandbox's own /tmp is not.
if [[ -n "${DELTA_OUT:-}" && -d "$(dirname "$DELTA_OUT")" ]]; then
  WORK=$(mktemp -d -p "$(dirname "$DELTA_OUT")")
else
  WORK=$(mktemp -d)
fi
# Every tool's temp files (scip-clang's per-TU shards, cmake, the converter) go there too.
export TMPDIR=$WORK

_HARNESS_ON_EXIT=()
# on_exit <command>: run <command> at exit, the latest registered first, before
# WORK is removed. A failing command does not stop the others.
on_exit() {
  _HARNESS_ON_EXIT=("$1" "${_HARNESS_ON_EXIT[@]}")
}
_harness_exit() {
  local cmd
  for cmd in "${_HARNESS_ON_EXIT[@]}"; do eval "$cmd" || true; done
  rm -rf "$WORK"
}
trap _harness_exit EXIT

# absolute_dir <var> <dir>: set <var> to the absolute path of <dir>; fails when it is not
# there. The parent is resolved first, as git follows `link/..` and a plain `cd` drops it as
# text. A `$(...)` would drop a newline at the end of a name and so name another directory.
absolute_dir() {
  local _dir=$2 _name
  while [[ "$_dir" == */ ]]; do _dir=${_dir%/}; done
  [[ "$2" == /* ]] || _dir=./$_dir # `cd` reads a bare name against CDPATH
  _name=${_dir##*/}
  _dir=${_dir%"$_name"}
  IFS= read -r -d '' "$1" < <(cd -P "${_dir:-/}" && cd "./$_name" && printf '%s\0' "$PWD")
}

# git_path <var> <dir> <flag>: set <var> to the path `git rev-parse <flag>` prints in <dir>,
# absolute and with every byte of it.
git_path() {
  local _out
  _out=$(git -C "$2" rev-parse "$3" 2>/dev/null && printf .) || return 1
  _out=${_out%$'\n.'}
  if [[ "$_out" != /* ]]; then
    absolute_dir "$1" "$2/$_out"
    return
  fi
  printf -v "$1" '%s' "$_out"
}

# origin_url <var> <dir>: set <var> to the URL of the origin <dir> names; fails without one.
# Git reads a relative path from the physical <dir>, which goes in front of it here. A colon
# before the first slash makes a URL or a `host:path` instead, by git's own rule.
origin_url() {
  local _url _top
  _url=$(git -C "$2" remote get-url origin 2>/dev/null && printf .) || return 1
  _url=${_url%$'\n.'}
  if [[ "$_url" != [/~]* && "${_url%%/*}" != *:* ]]; then
    git_path _top "$2" --show-toplevel || return 1
    _url=$_top/$_url
  fi
  printf -v "$1" '%s' "$_url"
}

# checkout_root <dir>: true when <dir> is a standalone git checkout, as the compiler worker
# requires: a real .git directory at its top, not a .git file, a symlink or a linked worktree.
checkout_root() {
  local git_dir top
  [[ -d "$1/.git" && ! -L "$1/.git" && ! -e "$1/.git/commondir" ]] || return 1
  git_path git_dir "$1" --absolute-git-dir && git_path top "$1" --show-toplevel || return 1
  [[ "$git_dir" -ef "$1/.git" && "$top" -ef "$1" ]]
}

# The exit status of a harness whose window base is not a commit of the
# checkout (rewritten history, a pruned mirror): no delta is written, and the
# caller should rerun as a full index.
EXIT_BASE_NOT_FOUND=3

# require_base <base> [dir]: exit EXIT_BASE_NOT_FOUND unless <base> is a commit
# of the repository at <dir> (default: the current directory).
require_base() {
  if ! git -C "${2:-.}" cat-file -e "$1^{commit}" 2>/dev/null; then
    echo "scip harness: base commit $1 not found in ${2:-$PWD}; rerun as a full index" >&2
    exit "$EXIT_BASE_NOT_FOUND"
  fi
}

# git_paths <git args...>: `git <args>` printing each path NUL-separated exactly as
# the tree names it (core.quotePath off, so a non-ASCII name is not C-quoted). NUL
# ends every name, so one holding a tab, a newline, a quote or a backslash is carried
# whole: a list never drops one of those, and a deletion always names the row the store
# holds. Callers pass -z. A name that is not UTF-8 is dropped with a warning
# (utf8_paths.py -z): no index holds a row under it, and a step that reads the list as
# text (a Python `open`, a locale-aware grep) would fail on it.
git_paths() {
  local -a status
  git -c core.quotePath=false "$@" | "$PYTHON" "$HARNESS_DIR/utf8_paths.py" -z
  status=("${PIPESTATUS[@]}")
  ((status[1] == 0)) || return "${status[1]}"
  return "${status[0]}"
}

# path_count <file>: the number of NUL-terminated names a git_paths list holds.
path_count() {
  grep -zc '' "$1" 2>/dev/null || true
}

# window_files <out_dir> <base> <head> [pathspec...]: the window's files in the
# current directory's repository, as <out_dir>/changed.txt (everything but
# deletions: what the index is read for) and <out_dir>/deleted.txt (deletions
# and a rename's old path: what the delta tombstones). Both are NUL-separated and
# hold every path git reported. Renames are split, so no old path hides inside a
# rename. Fails when git cannot diff the window.
window_files() {
  local out=$1 base=$2 head=$3
  shift 3
  : >"$out/changed.txt"
  : >"$out/deleted.txt"
  git_paths diff --no-ext-diff --no-textconv --name-only -z --no-renames --diff-filter=d --end-of-options "$base" "$head" -- "$@" \
    >"$out/changed.txt" \
    && git_paths diff --no-ext-diff --no-textconv --name-only -z --no-renames --diff-filter=D --end-of-options "$base" "$head" -- "$@" \
      >"$out/deleted.txt"
}

# convert_delta <scip_to_delta.py args...>: with DELTA_OUT set, write the
# JSON delta there (the in-server workers' mode); otherwise upload it to
# LOOM_BASE_URL with the writer token LOOM_API_KEY, addressed to ORG / NS
# when they are set. A document that fails to parse or convert is skipped with
# a warning on stderr; SCIP_STOP_ON_FAILED_DOCUMENT=1 fails the run on it instead.
convert_delta() {
  if [[ "${SCIP_STOP_ON_FAILED_DOCUMENT:-0}" == "1" ]]; then
    set -- "$@" --stop-on-failed-document
  fi
  if [[ -n "${DELTA_OUT:-}" ]]; then
    "$PYTHON" "$HARNESS_DIR/scip_to_delta.py" "$@" --dry-run "$DELTA_OUT"
    return
  fi
  local up=(--loom-url "${LOOM_BASE_URL:?loom url required in upload mode}"
    --token "${LOOM_API_KEY:?LOOM_API_KEY (writer token) is required in upload mode}")
  [[ -n "${ORG:-}" ]] && up+=(--org "$ORG")
  [[ -n "${NS:-}" ]] && up+=(--namespace "$NS")
  "$PYTHON" "$HARNESS_DIR/scip_to_delta.py" "$@" "${up[@]}"
}
