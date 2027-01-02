"""run_typescript_delta.sh expands an umbrella root and indexes only the
projects touched by a delta. scip-typescript and the converter are stubs."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "run_typescript_delta.sh"
)

# Discovery, plan and merge read project file lists with the TypeScript compiler.
pytestmark = pytest.mark.usefixtures("ts_compiler")

_FAKE_SCIP = """#!/usr/bin/env bash
{
  printf 'run'
  for a in "$@"; do printf '\\t%s' "$a"; done
  printf '\\n'
} >>"$CALLS"
# The member tsconfig the indexer reads, one line per target.
for a in "$@"; do
  if [[ -f "$a/tsconfig.json" ]]; then
    printf '%s\\t%s\\n' "$a" "$(tr -d '\\n' <"$a/tsconfig.json")" >>"$CALLS.tsconfig"
  elif [[ "$a" == *.json && -f "$a" ]]; then
    # A member named by its config file, and the package tsconfig.json beside it.
    for c in "$a" "${a%/*}/tsconfig.json"; do
      [[ -f "$c" ]] && printf '%s\\t%s\\n' "$c" "$(tr -d '\\n' <"$c")" >>"$CALLS.tsconfig"
    done
  fi
  if [[ -n "${FAIL_TARGET:-}" && "$a" == "$FAIL_TARGET" ]]; then
    echo "error TS5023: Unknown compiler option" >&2
    exit "${FAIL_RC:-1}"
  fi
done
while [[ $# -gt 0 ]]; do [[ "$1" == "--output" ]] && : >"$2"; shift; done
"""

_FAKE_PYTHON = """#!/usr/bin/env bash
# Forward discover/filter/merge/paths/utf8 to the real helpers; stub only the converter.
case "${1-}" in
  *scip_ts_projects.py|*scip_merge_indexes.py|*scip_ts_paths.py|*utf8_paths.py) exec "$REAL_PYTHON" "$@" ;;
  *scip_to_delta.py) [[ -n "${REAL_CONVERT:-}" ]] && exec "$REAL_PYTHON" "$@" ;;
esac
{
  printf 'convert'
  for a in "$@"; do printf '\\t%s' "$a"; done
  printf '\\n'
} >>"$CALLS"
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  if [[ "${args[i]}" == --failed-files ]]; then
    f="${args[i + 1]}"
    # A name holding a tab or a newline rides the list NUL-separated, one entry, as
    # the merge writes it; a plain list stays newline-separated. Read either shape,
    # as the converter's `_path_list` reads it.
    if [[ $(wc -c <"$f") -ne $(tr -d '\\000' <"$f" | wc -c) ]]; then
      while IFS= read -r -d '' p; do printf 'failed\\t%s\\n' "${p//$'\\n'/\\\\n}" >>"$CALLS"; done <"$f"
    else
      while IFS= read -r p; do printf 'failed\\t%s\\n' "$p" >>"$CALLS"; done <"$f"
    fi
  fi
done
while [[ $# -gt 0 ]]; do
  [[ "$1" == "--dry-run" ]] && echo '{}' >"$2"
  [[ "$1" == "--index" && -n "${MERGED-}" ]] && cp "$2" "$MERGED"
  shift
done
"""

# Indexes like scip-typescript 0.4.0: each target, after the projects it
# references (depth first, each argument once per process), writes one
# document per project and logs the tsconfig of every project it indexes.
_FAKE_SCIP_INDEXING = """#!/usr/bin/env bash
{
  printf 'run'
  for a in "$@"; do printf '\\t%s' "$a"; done
  printf '\\n'
} >>"$CALLS"
if [[ -n "${KILL_PROJECT-}" && "$2" == *"$KILL_PROJECT"* ]]; then
  echo "error: no files got indexed. To fix this problem, make sure that the TypeScript projects"
  exit 137
fi
if [[ -n "${BROKEN_PROJECT-}" && "$2" == *"$BROKEN_PROJECT"* ]]; then
  # A tsconfig that fails to load: the diagnostics go to stdout, then the same report.
  echo "error TS5023: Unknown compiler option 'bogusOption'."
  echo
  echo "error: no files got indexed. To fix this problem, make sure that the TypeScript projects"
  exit 1
fi
exec "$REAL_PYTHON" "$SCIP_WRITER" "$@"
"""

_SCIP_WRITER = """
import json, os, sys
sys.path.insert(0, os.environ["SCIP_VENDOR"])
import scip_pb2

args = sys.argv[2:]
out = args[args.index("--output") + 1]
targets = [a for a in args[: args.index("--output")] if not a.startswith("-")]
index = scip_pb2.Index()
seen = set()

def walk(root):
    if root in seen:
        return
    seen.add(root)
    path = os.path.abspath(root)
    config = os.path.join(path, "tsconfig.json") if os.path.isdir(path) else path
    data = json.load(open(config))
    for ref in data.get("references", []):
        walk(os.path.normpath(os.path.join(os.path.dirname(config), ref["path"])))
    if data.get("files") == [] or any("nothing" in i for i in data.get("include", [])):
        return
    with open(os.environ["INDEXED"], "a") as log:
        log.write(os.path.relpath(config) + "\\n")
    doc = index.documents.add()
    doc.relative_path = os.path.relpath(os.path.dirname(config)) + "/indexed.ts"

for target in targets:
    walk(target)
if not index.documents:
    # 0.4.0: a process that indexed no document exits 1 and deletes its output.
    print(
        "error: no files got indexed. To fix this problem, make sure that the TypeScript"
        f" projects {json.dumps(targets)} contain input files or reference other projects."
    )
    sys.exit(1)
open(out, "wb").write(index.SerializeToString())
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def _run(
    tmp_path: Path,
    repo: Path,
    base: str,
    head: str,
    extra_env: dict[str, str] | None = None,
    scip: str = _FAKE_SCIP,
) -> str:
    proc, log = _run_status(tmp_path, repo, base, head, extra_env, scip=scip)
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode, proc.args, output=proc.stdout, stderr=proc.stderr
        )
    return log


def _run_status(
    tmp_path: Path,
    repo: Path,
    base: str,
    head: str,
    extra_env: dict[str, str] | None = None,
    scip: str = _FAKE_SCIP,
) -> tuple[subprocess.CompletedProcess[str], str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls"
    calls.unlink(missing_ok=True)
    Path(f"{calls}.tsconfig").unlink(missing_ok=True)
    for name, body in (("scip-typescript", scip), ("python", _FAKE_PYTHON)):
        dest = bin_dir / name
        dest.write_text(body)
        dest.chmod(0o755)
    import shutil

    # The wrapper must call the real helper; record its path.
    env = {
        **os.environ,
        "CALLS": str(calls),
        "DELTA_OUT": str(tmp_path / "delta.json"),
        "PYTHON": str(bin_dir / "python"),
        "REAL_PYTHON": shutil.which("python3") or "python3",
        "SCIP_TYPESCRIPT": str(bin_dir / "scip-typescript"),
        **(extra_env or {}),
    }
    # Don't leak a parent SCIP_TS_PROJECTS into the test.
    env.pop("SCIP_TS_PROJECTS", None)
    env.pop("SCIP_STOP_ON_FAILED_DOCUMENT", None)
    env.pop("SCIP_TS_PATHS", None)
    env.update(extra_env or {})
    proc = subprocess.run(
        ["bash", str(_SCRIPT), str(repo), base, head],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    return proc, calls.read_bytes().decode() if calls.exists() else ""


def _runs(log: str) -> list[list[str]]:
    """Indexer invocations, each a list of argv (tabs, so a path may contain a space), one
    a line ended by its newline, as a path may hold a carriage return."""
    runs = []
    for line in log.split("\n"):
        if line.startswith("run"):
            runs.append(line.split("\t")[1:])
    return runs


def _targets(runs: list[list[str]]) -> list[str]:
    out = []
    for run in runs:
        assert run[0] == "index"
        output_at = run.index("--output")
        # One process per member: a single target between `index` and `--output`.
        assert output_at == 2, run
        out.append(run[1])
    return out


def _indexed_tsconfigs(tmp_path: Path) -> dict[str, dict[str, Any]]:
    """The tsconfig.json each member had when the indexer ran, by target."""
    out = {}
    for line in (tmp_path / "calls.tsconfig").read_text().splitlines():
        target, text = line.split("\t", 1)
        out[target] = json.loads(text)
    return out


def test_umbrella_workspace_members_resolve_unbuilt_packages(tmp_path: Path) -> None:
    """An umbrella over an unbuilt workspace keeps the dist-export paths rewrite.

    `@x/lib` exports `dist/`, which exists only after a build. Each member is
    indexed through its own tsconfig, so the rewrite must reach that tsconfig
    or `app`'s import of `@x/lib` resolves to nothing and its edges are lost.
    """
    repo = tmp_path / "repo"
    files = {
        "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/package.json": json.dumps({"name": "@x/app"}),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": 'import { b } from "@x/lib";\nexport const a = b;\n',
        "packages/lib/package.json": json.dumps(
            {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
        ),
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/index.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    app = _indexed_tsconfigs(tmp_path)["packages/app"]
    assert app["compilerOptions"]["paths"] == {"@x/lib": ["../lib/src/index.ts"]}
    # The rewrite is undone once the pass ends.
    assert json.loads((repo / "packages/app/tsconfig.json").read_text()) == {"include": ["src"]}


def _lib_manifest(target: str, **extra: str) -> str:
    return json.dumps({"name": "@x/lib", **extra, "exports": {".": target}})


def _lib_workspace(tmp_path: Path, sources: dict[str, str], *, umbrella: bool = True) -> Path:
    """An unbuilt pnpm workspace whose `app` imports `@x/lib`, which exports
    `./dist/index.js`, with `sources` below `packages/lib/src`, committed once: under an
    umbrella root tsconfig, or with no root tsconfig, which indexes it with no member
    list."""
    repo = tmp_path / "repo"
    root = {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
    files = {
        "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
        **({"tsconfig.json": json.dumps(root)} if umbrella else {}),
        "packages/app/package.json": json.dumps({"name": "@x/app"}),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": 'import { b } from "@x/lib";\nexport const a = b;\n',
        "packages/lib/package.json": _lib_manifest("./dist/index.js"),
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        **{f"packages/lib/src/{name}": text for name, text in sources.items()},
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _commit(repo, "base")
    return repo


def test_a_window_that_retargets_a_package_export_rebuilds_every_member(tmp_path: Path) -> None:
    """The rewrite maps `@x/lib` to the source of the file its `exports` names in each
    other member's config, so retargeting `packages/lib/package.json` from
    `./dist/index.js` to `./dist/two.js` moves `app`'s import to `lib/src/two.ts`,
    though no file of `app` changed. The window rebuilds every member, `app` through the
    new alias. A manifest edit that moves no alias, a version bump, rebuilds `lib`
    alone."""
    sources = {"index.ts": "export const b = 1;\n", "two.ts": "export const b = 2;\n"}
    repo = _lib_workspace(tmp_path, sources)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/lib/package.json").write_text(_lib_manifest("./dist/two.js"))
    head = _commit(repo, "retarget")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    app = _indexed_tsconfigs(tmp_path)["packages/app"]
    assert app["compilerOptions"]["paths"] == {"@x/lib": ["../lib/src/two.ts"]}
    (repo / "packages/lib/package.json").write_text(_lib_manifest("./dist/two.js", version="1.0.1"))
    bumped = _commit(repo, "bump")
    log = _run(tmp_path, repo, head, bumped)
    assert _targets(_runs(log)) == ["packages/lib"]


def test_a_window_that_retargets_an_export_rebuilds_every_member_without_the_rewrite(
    tmp_path: Path,
) -> None:
    """With the paths rewrite off, the workspace's link `node_modules/@x/lib` leads the
    compiler to `packages/lib`, and `app`, under NodeNext, resolves `@x/lib` by the
    export its `package.json` names. Retargeting that export from `./src/index.ts` to
    `./src/two.ts` moves `app`'s import, though no file of `app` changed: the window
    rebuilds every member, or `app`'s edge to `src/index.ts` would stay current. So does a
    version bump, by which the compiler merges `packages/lib` with another copy of
    `@x/lib`, as the check does not look for one."""
    sources = {"index.ts": "export const b = 1;\n", "two.ts": "export const b = 2;\n"}
    repo = _lib_workspace(tmp_path, sources)
    (repo / "packages/lib/package.json").write_text(_lib_manifest("./src/index.ts"))
    node = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    app = {"compilerOptions": node, "include": ["src"]}
    (repo / "packages/app/tsconfig.json").write_text(json.dumps(app))
    (repo / ".gitignore").write_text("node_modules/\n")  # installed, as a checkout's is
    (repo / "node_modules/@x").mkdir(parents=True)
    (repo / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(repo, "resolve through the workspace link")
    (repo / "packages/lib/package.json").write_text(_lib_manifest("./src/two.ts"))
    head = _commit(repo, "retarget")
    env = {"SCIP_TS_PATHS": "0"}
    assert _targets(_runs(_run(tmp_path, repo, base, head, env))) == [
        "packages/app",
        "packages/lib",
    ]
    (repo / "packages/lib/package.json").write_text(_lib_manifest("./src/two.ts", version="2"))
    bumped = _commit(repo, "bump")
    assert _targets(_runs(_run(tmp_path, repo, head, bumped, env))) == [
        "packages/app",
        "packages/lib",
    ]


def test_an_added_earlier_source_of_an_export_rebuilds_every_member_without_the_rewrite(
    tmp_path: Path,
) -> None:
    """With the paths rewrite off, `app` resolves `@x/lib` through the workspace's link
    `node_modules/@x/lib` by its export `./src/index.js`, which NodeNext reads as
    `src/index.ts` before `src/index.tsx`. Adding `src/index.ts` beside `src/index.tsx`
    moves `app`'s import, though no file of `app` and no manifest changed: the window
    rebuilds every member. An added file the export does not reach rebuilds `lib` alone,
    and so does the same window where no link leads `app` to the package."""
    repo = _lib_workspace(tmp_path, {"index.tsx": "export const b = 1;\n"})
    (repo / "packages/lib/package.json").write_text(_lib_manifest("./src/index.js"))
    node = {"module": "NodeNext", "moduleResolution": "NodeNext", "jsx": "react-jsx"}
    (repo / "packages/app/tsconfig.json").write_text(
        json.dumps({"compilerOptions": node, "include": ["src"]})
    )
    (repo / ".gitignore").write_text("node_modules/\n")  # installed, as a checkout's is
    (repo / "node_modules/@x").mkdir(parents=True)
    (repo / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(repo, "resolve through the workspace link")
    (repo / "packages/lib/src/index.ts").write_text("export const b = 2;\n")
    head = _commit(repo, "an earlier source")
    env = {"SCIP_TS_PATHS": "0"}
    members = ["packages/app", "packages/lib"]
    assert _targets(_runs(_run(tmp_path, repo, base, head, env))) == members
    (repo / "packages/lib/src/helper.ts").write_text("export const h = 1;\n")
    helper = _commit(repo, "helper")
    assert _targets(_runs(_run(tmp_path, repo, head, helper, env))) == ["packages/lib"]
    (repo / "node_modules/@x/lib").unlink()
    assert _targets(_runs(_run(tmp_path, repo, base, head, env))) == ["packages/lib"]


@pytest.mark.parametrize("rewrite", ["0", "1"], ids=["linked", "rewrite"])
@pytest.mark.parametrize("joint", [".", "/"], ids=["dotted", "directory"])
@pytest.mark.parametrize("held", [True, False], ids=["held", "unaliased"])
def test_an_added_suffixed_source_of_an_export_rebuilds_every_member(
    tmp_path: Path, rewrite: str, joint: str, held: bool
) -> None:
    """`app` sets `moduleSuffixes: [".native", ""]`, which its `base` config gives it, so
    the compiler tries `src/index.native.ts` before `src/index.ts` for the export
    `./src/index.js` it reaches through the workspace's link `node_modules/@x/lib`, and
    for the alias `src/index.ts` the paths rewrite writes. Adding `src/index.native.ts`
    moves `app`'s import, though no file of `app` and no manifest changed: the window
    rebuilds every member. An added file of a suffix `app` does not set rebuilds `lib`
    alone. A suffix `/native` names a directory: the compiler joins it to the name as it
    is, and tries `src/index/native.ts`. Where the base holds no `src/index.ts`, the
    rewrite writes no alias for the export, and the compiler resolves it through the link
    under the rewrite too."""
    repo = _lib_workspace(tmp_path, {"index.ts" if held else "other.ts": "export const b = 1;\n"})
    (repo / "packages/lib/package.json").write_text(_lib_manifest("./src/index.js"))
    node = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    suffixes = {"compilerOptions": {"moduleSuffixes": [f"{joint}native", ""]}}
    (repo / "packages/app/base.json").write_text(json.dumps(suffixes))
    app = {"extends": "./base.json", "compilerOptions": node, "include": ["src"]}
    (repo / "packages/app/tsconfig.json").write_text(json.dumps(app))
    (repo / ".gitignore").write_text("node_modules/\n")  # installed, as a checkout's is
    (repo / "node_modules/@x").mkdir(parents=True)
    (repo / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(repo, "resolve through the workspace link")
    native = repo / f"packages/lib/src/index{joint}native.ts"
    native.parent.mkdir(exist_ok=True)
    native.write_text("export const b = 2;\n")
    head = _commit(repo, "a suffixed source")
    env = {"SCIP_TS_PATHS": rewrite}
    members = ["packages/app", "packages/lib"]
    assert _targets(_runs(_run(tmp_path, repo, base, head, env))) == members
    (repo / f"packages/lib/src/index{joint}web.ts").write_text("export const b = 3;\n")
    web = _commit(repo, "a suffix app does not set")
    assert _targets(_runs(_run(tmp_path, repo, head, web, env))) == ["packages/lib"]


@pytest.mark.parametrize("rewrite", ["0", "1"], ids=["linked", "rewrite"])
@pytest.mark.parametrize("umbrella", [True, False], ids=["members", "workspace"])
def test_an_added_suffixed_source_of_its_own_export_converts_a_package_whole(
    tmp_path: Path, rewrite: str, umbrella: bool
) -> None:
    """`@x/lib`, an ES module under NodeNext with `moduleSuffixes: [".native", ""]`, imports
    its own name in `src/use.ts`, which the compiler resolves by the package's `exports`
    with no link and no alias: `./src/index.js` reads as `src/index.native.ts` before
    `src/index.ts`. Adding `src/index.native.ts` moves that import, though `use.ts` did
    not change: the window converts `lib`'s index whole, not the files it changed alone.
    It rebuilds no other member: `app` sets no `.native` suffix, so the alias it takes
    under the rewrite names `src/index.ts` still, and no link leads it to `lib`. An added
    file of a suffix `lib` does not set converts the files the window changed."""
    repo = _lib_workspace(tmp_path, {"index.ts": "export const b = 1;\n"}, umbrella=umbrella)
    lib = repo / "packages/lib"
    manifest = {"name": "@x/lib", "type": "module", "exports": {".": "./src/index.js"}}
    (lib / "package.json").write_text(json.dumps(manifest))
    native = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    config = {"compilerOptions": {**native, "moduleSuffixes": [".native", ""]}, "include": ["src"]}
    (lib / "tsconfig.json").write_text(json.dumps(config))
    (lib / "src/use.ts").write_text('import { b } from "@x/lib";\nexport const u = b;\n')
    base = _commit(repo, "a package that imports its own name")
    (lib / "src/index.native.ts").write_text("export const b = 2;\n")
    head = _commit(repo, "a suffixed source")
    env = {"SCIP_TS_PATHS": rewrite}
    log = _run(tmp_path, repo, base, head, env)
    if umbrella:
        assert _targets(_runs(log)) == ["packages/lib"]
    assert "--changed-files" not in _convert_args(log)
    (lib / "src/index.web.ts").write_text("export const b = 3;\n")
    web = _commit(repo, "a suffix lib does not set")
    log = _run(tmp_path, repo, head, web, env)
    if umbrella:
        assert _targets(_runs(log)) == ["packages/lib"]
    assert "--changed-files" in _convert_args(log)


@pytest.mark.parametrize("rewrite", ["0", "1"], ids=["linked", "rewrite"])
def test_an_added_suffixed_source_of_a_hash_import_converts_a_root_project_whole(
    tmp_path: Path, rewrite: str
) -> None:
    """The checkout's `tsconfig.json`, beside no `package.json`, is one project, which the
    pass indexes with no member list, and includes `packages/lib/src` under NodeNext and
    `[".native", ""]`. `lib`'s `src/use.ts` imports `#feature`, which `lib`'s manifest maps
    to `./src/index.js`, so adding `src/index.native.ts` moves that import, though `use.ts`
    did not change: the window converts the whole index. An added file of a suffix the
    root config does not set converts the files the window changed."""
    repo = tmp_path / "repo"
    options = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    root = {"compilerOptions": {**options, "moduleSuffixes": [".native", ""]}}
    manifest = {"name": "@x/lib", "imports": {"#feature": "./src/index.js"}}
    files = {
        "tsconfig.json": json.dumps({**root, "include": ["packages/lib/src"]}),
        "packages/lib/package.json": json.dumps(manifest),
        "packages/lib/src/index.ts": "export const f = 1;\n",
        "packages/lib/src/use.ts": 'import { f } from "#feature";\nexport const u = f;\n',
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    base = _commit(repo, "a root project that includes a package's sources")
    (repo / "packages/lib/src/index.native.ts").write_text("export const f = 2;\n")
    head = _commit(repo, "a suffixed source")
    env = {"SCIP_TS_PATHS": rewrite}
    log = _run(tmp_path, repo, base, head, env)
    assert [_project_args(run) for run in _runs(log)] == [[]]
    assert "--changed-files" not in _convert_args(log)
    (repo / "packages/lib/src/index.web.ts").write_text("export const f = 3;\n")
    web = _commit(repo, "a suffix the root config does not set")
    assert "--changed-files" in _convert_args(_run(tmp_path, repo, head, web, env))


@pytest.mark.parametrize("rewrite", ["0", "1"], ids=["linked", "rewrite"])
@pytest.mark.parametrize("missed", ["project-alias", "no-empty-suffix"])
def test_an_added_suffixed_source_rebuilds_a_member_whose_alias_resolves_to_no_file(
    tmp_path: Path, rewrite: str, missed: str
) -> None:
    """`app`, CommonJS under NodeNext, takes `@x/lib` by its `require` export
    `./src/index.js` through the workspace's link `node_modules/@x/lib` wherever the
    alias in effect resolves to no file. Its own `paths` entry `@x/*` matches `@x/lib`, so
    the paths rewrite writes no alias, and `./generated/*` names no file. Or its
    `moduleSuffixes` hold no empty entry, so the compiler tries the alias
    `src/import.ts` the rewrite writes, after the `import` export, only under `.native`,
    and finds no file. Adding `src/index.native.ts` moves `app`'s import, though no
    file of `app` and no manifest changed: the window rebuilds every member. An added
    file of a suffix `app` does not set rebuilds `lib` alone."""
    sources = {"import.ts": "export const b = 1;\n", "index.ts": "export const b = 1;\n"}
    repo = _lib_workspace(tmp_path, sources)
    conditions = {"import": "./src/import.js", "require": "./src/index.js"}
    manifest = {"name": "@x/lib", "exports": {".": conditions}}
    (repo / "packages/lib/package.json").write_text(json.dumps(manifest))
    options: dict[str, Any] = {"module": "NodeNext", "moduleResolution": "NodeNext"}
    if missed == "project-alias":
        options |= {"moduleSuffixes": [".native", ""], "paths": {"@x/*": ["./generated/*"]}}
    else:
        options |= {"moduleSuffixes": [".native"]}
    app = {"compilerOptions": options, "include": ["src"]}
    (repo / "packages/app/tsconfig.json").write_text(json.dumps(app))
    (repo / ".gitignore").write_text("node_modules/\n")  # installed, as a checkout's is
    (repo / "node_modules/@x").mkdir(parents=True)
    (repo / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(repo, "resolve through the workspace link")
    (repo / "packages/lib/src/index.native.ts").write_text("export const b = 2;\n")
    head = _commit(repo, "a suffixed source")
    env = {"SCIP_TS_PATHS": rewrite}
    members = ["packages/app", "packages/lib"]
    assert _targets(_runs(_run(tmp_path, repo, base, head, env))) == members
    (repo / "packages/lib/src/index.web.ts").write_text("export const b = 3;\n")
    web = _commit(repo, "a suffix app does not set")
    assert _targets(_runs(_run(tmp_path, repo, head, web, env))) == ["packages/lib"]


@pytest.mark.parametrize(
    ("layout", "named"),
    [("referenced", True), ("referenced", False), ("unread", False)],
    ids=["referenced-named", "referenced-workspace", "unread-workspace"],
)
def test_an_added_suffixed_source_rebuilds_a_member_whose_suffixes_its_config_does_not_set(
    tmp_path: Path, layout: str, named: bool
) -> None:
    """`app`'s `moduleSuffixes: [".native", ""]` sit in `tsconfig.app.json`, which its
    `tsconfig.json` references, and the compiler builds that project under its own
    options; or in the config `app` extends through a package's export, which the paths
    rewrite cannot follow, so it leaves `app`'s config as it is and the compiler resolves
    `@x/lib` itself, through the workspace's link `node_modules/@x/lib`. Either way it
    tries `src/index.native.ts` first, and adding it rebuilds every member SCIP_TS_PROJECTS
    names, which runs no rewrite, or under the rewrite, with no member list, converts the
    whole index."""
    repo = _lib_workspace(tmp_path, {"index.ts": "export const b = 1;\n"}, umbrella=False)
    (repo / "packages/lib/package.json").write_text(_lib_manifest("./src/index.js"))
    app_dir = repo / "packages/app"
    native = {
        "module": "NodeNext",
        "moduleResolution": "NodeNext",
        "moduleSuffixes": [".native", ""],
    }
    if layout == "referenced":
        app = {"files": [], "references": [{"path": "./tsconfig.app.json"}]}
        (app_dir / "tsconfig.app.json").write_text(
            json.dumps({"compilerOptions": native, "include": ["src"]})
        )
    else:
        config = repo / "node_modules/@x/config"
        config.mkdir(parents=True)
        exports = {"./native": "./configs/native.json"}
        (config / "package.json").write_text(json.dumps({"name": "@x/config", "exports": exports}))
        (config / "configs").mkdir()
        (config / "configs/native.json").write_text(json.dumps({"compilerOptions": native}))
        app = {"extends": "@x/config/native", "include": ["src"]}
    (app_dir / "tsconfig.json").write_text(json.dumps(app))
    (repo / ".gitignore").write_text("node_modules/\n")  # installed, as a checkout's is
    (repo / "node_modules/@x").mkdir(parents=True, exist_ok=True)
    (repo / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(repo, "resolve through the workspace link")
    (repo / "packages/lib/src/index.native.ts").write_text("export const b = 2;\n")
    head = _commit(repo, "a suffixed source")
    if named:
        # `app` runs as the project it references
        env = {"SCIP_TS_PROJECTS": "packages/app packages/lib"}
        assert _targets(_runs(_run(tmp_path, repo, base, head, env))) == [
            str(app_dir / "tsconfig.app.json"),
            "packages/lib",
        ]
    else:
        log = _run(tmp_path, repo, base, head)
        assert [run[:2] for run in _runs(log)] == [["index", "--pnpm-workspaces"]]
        assert "--changed-files" not in _convert_args(log)


_CJS_EXPORT = {"exports": {".": {"import": "./src/import.js", "require": "./src/index.js"}}}
# (manifest, the package's files, the window's change, files no resolution reaches)
_RESOLUTIONS: dict[
    str, tuple[dict[str, Any], dict[str, str], dict[str, str | None], tuple[str, ...]]
] = {
    # a CommonJS app takes the `require` export, which `src/index.ts` now answers
    "condition": (
        _CJS_EXPORT,
        {"src/import.ts": "export const b = 1;\n", "src/index.js": "exports.b = 2;\n"},
        {"src/index.ts": "export const b = 3;\n"},
        ("src/helper.ts",),
    ),
    # and once `src/index.ts` is gone, `src/index.js` does
    "condition-deleted": (
        _CJS_EXPORT,
        {
            "src/import.ts": "export const b = 1;\n",
            "src/index.js": "exports.b = 2;\n",
            "src/index.ts": "export const b = 3;\n",
        },
        {"src/index.ts": None},
        ("src/helper.ts",),
    ),
    # the compiler reads a declaration beside the JavaScript file an export names
    "declaration": (
        {"exports": {".": "./src/index.js"}},
        {"src/index.js": "exports.b = 2;\n"},
        {"src/index.d.ts": "export declare const b: number;\n"},
        ("src/helper.ts",),
    ),
    # `typesVersions` sends every path of the package below `alt/`
    "types-versions": (
        {"main": "./src/index.js", "typesVersions": {"*": {"*": ["alt/*"]}}},
        {"src/index.js": "exports.b = 2;\n"},
        {"alt/src/index.ts": "export const b = 3;\n"},
        ("src/helper.ts",),
    ),
    # a pattern export's `require` target takes any module below `src/`, though the
    # rewrite expands the `import` one, and no file there that is no module
    "pattern": (
        {"exports": {"./*": {"import": "./mjs/*.js", "require": "./src/*.js"}}},
        {"mjs/feature.js": "export const b = 1;\n", "src/feature.ts": "export const b = 2;\n"},
        {"src/deep/nested.ts": "export const n = 1;\n"},
        ("src/README.md", "tools/helper.ts"),
    ),
    # an unbuilt `dist/` pattern takes the entries below `src/`, not the package's tests
    "build-pattern": (
        {"exports": {"./*": "./dist/*.js"}},
        {"src/feature.ts": "export const b = 2;\n"},
        {"src/deep/nested.ts": "export const n = 1;\n"},
        ("test/feature.test.ts",),
    ),
    # with no `src/` either, it takes the entries below the package's top, as `_source_for`
    # reads `./dist/feature.js` as `feature.ts` there: every module of the package is one
    "top-pattern": (
        {"exports": {"./*": "./dist/*.js"}},
        {"feature.ts": "export const b = 2;\n"},
        {"deep/nested.ts": "export const n = 1;\n"},
        (),
    ),
}


@pytest.mark.parametrize("case", sorted(_RESOLUTIONS))
def test_a_window_that_moves_another_resolution_rebuilds_every_member_without_the_rewrite(
    tmp_path: Path, case: str
) -> None:
    """With the paths rewrite off, the CommonJS `app` resolves `@x/lib` through the
    workspace's link `node_modules/@x/lib` by the compiler's own rules: the export's
    condition the importing file takes, a declaration beside the file it names, a
    `typesVersions` redirect, any entry below a pattern's root. A window that adds or
    deletes a file one of them takes moves `app`'s import, though the export the rewrite
    reads stays as it was: the window rebuilds every member. Added files no resolution
    reaches, a file below a pattern's root that is no module among them, rebuild `lib`
    alone, where the package has a module no resolution reaches."""
    manifest, sources, change, unreached = _RESOLUTIONS[case]
    repo = _lib_workspace(tmp_path, {})
    lib = repo / "packages/lib"
    (lib / "package.json").write_text(json.dumps({"name": "@x/lib", **manifest}))
    for rel, text in sources.items():
        (lib / rel).parent.mkdir(parents=True, exist_ok=True)
        (lib / rel).write_text(text)
    node = {"module": "NodeNext", "moduleResolution": "NodeNext", "allowJs": True}
    (repo / "packages/app/tsconfig.json").write_text(
        json.dumps({"compilerOptions": node, "include": ["src"]})
    )
    (repo / ".gitignore").write_text("node_modules/\n")  # installed, as a checkout's is
    (repo / "node_modules/@x").mkdir(parents=True)
    (repo / "node_modules/@x/lib").symlink_to("../../packages/lib")
    base = _commit(repo, "resolve through the workspace link")
    for rel, text in change.items():
        if text is None:
            (lib / rel).unlink()
            continue
        (lib / rel).parent.mkdir(parents=True, exist_ok=True)
        (lib / rel).write_text(text)
    head = _commit(repo, "a file another resolution takes")
    env = {"SCIP_TS_PATHS": "0"}
    members = ["packages/app", "packages/lib"]
    assert _targets(_runs(_run(tmp_path, repo, base, head, env))) == members
    if not unreached:
        return
    for rel in unreached:
        (lib / rel).parent.mkdir(parents=True, exist_ok=True)
        (lib / rel).write_text("export const h = 1;\n")
    window = _commit(repo, "files no resolution reaches")
    assert _targets(_runs(_run(tmp_path, repo, head, window, env))) == ["packages/lib"]


def test_a_window_that_moves_the_source_of_a_package_export_rebuilds_every_member(
    tmp_path: Path,
) -> None:
    """With `packages/lib/package.json` unchanged, the rewrite maps `@x/lib` to the first
    source its `./dist/index.js` export can come from: `src/index.ts`, and once that is
    gone `src/index/index.ts`. Moving the file there moves `app`'s import, though the
    window changes no file of `app` and no manifest: it rebuilds and converts every
    member, `app` through the new alias. An added file the export reaches after the one it
    takes, an edit of the file it takes and a file it does not reach rebuild `lib` alone,
    as does the move on a pass without the rewrite."""
    repo = _lib_workspace(tmp_path, {"index.ts": "export const b = 1;\n"})
    base = _git(repo, "rev-parse", "HEAD")
    src = repo / "packages/lib/src"
    (src / "index").mkdir()
    (src / "index.ts").rename(src / "index/index.ts")
    head = _commit(repo, "move")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    app = _indexed_tsconfigs(tmp_path)["packages/app"]
    assert app["compilerOptions"]["paths"] == {"@x/lib": ["../lib/src/index/index.ts"]}
    assert "--changed-files" not in _convert_args(log)
    assert "--full" in _convert_args(log)
    log = _run(tmp_path, repo, base, head, {"SCIP_TS_PATHS": "0"})
    assert _targets(_runs(log)) == ["packages/lib"]
    for name, text in (
        ("index/index.tsx", "export const b = 2;\n"),
        ("index/index.ts", "export const b = 3;\n"),
        ("helper.ts", "export const h = 1;\n"),
    ):
        (src / name).write_text(text)
        window = _commit(repo, name)
        log = _run(tmp_path, repo, head, window)
        assert _targets(_runs(log)) == ["packages/lib"], name
        assert "--changed-files" in _convert_args(log), name
        head = window


def test_a_window_that_moves_the_source_of_a_package_export_converts_the_whole_workspace(
    tmp_path: Path,
) -> None:
    """With no member list, the rewrite writes `@x/lib` into each package's tsconfig, so
    moving `packages/lib/src/index.ts` to `src/index/index.ts` moves `app`'s import as it
    does under an umbrella: the config check counts the window, and the whole index is
    converted. Adding a file the export does not reach converts the files it changed."""
    repo = _lib_workspace(tmp_path, {"index.ts": "export const b = 1;\n"}, umbrella=False)
    base = _git(repo, "rev-parse", "HEAD")
    src = repo / "packages/lib/src"
    (src / "index").mkdir()
    (src / "index.ts").rename(src / "index/index.ts")
    head = _commit(repo, "move")
    log = _run(tmp_path, repo, base, head)
    assert [run[:2] for run in _runs(log)] == [["index", "--pnpm-workspaces"]]
    assert "--changed-files" not in _convert_args(log)
    assert "--full" in _convert_args(log)
    (src / "helper.ts").write_text("export const h = 1;\n")
    window = _commit(repo, "helper")
    log = _run(tmp_path, repo, head, window)
    assert "--changed-files" in _convert_args(log)
    assert "--full" not in _convert_args(log)


def test_a_window_that_moves_an_export_source_rebuilds_a_member_inside_its_package(
    tmp_path: Path,
) -> None:
    """A member directory with neither a `tsconfig.json` nor a `package.json`, such as
    `packages/lib/examples` inside `@x/lib`, is indexed through a generated config beside
    a stub `package.json`, which makes the member the owner of that config, so the
    rewrite gives it the aliases of `@x/lib`. Moving `src/index.ts` to
    `src/index/index.ts` moves its import: the window rebuilds both members, `examples`
    through the new alias, and converts them whole."""
    repo = tmp_path / "repo"
    root = {
        "files": [],
        "references": [{"path": "packages/lib"}, {"path": "packages/lib/examples"}],
    }
    files = {
        "tsconfig.json": json.dumps(root),
        "packages/lib/package.json": _lib_manifest("./dist/index.js"),
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/index.ts": "export const b = 1;\n",
        "packages/lib/examples/main.ts": 'import { b } from "@x/lib";\nexport const m = b;\n',
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    base = _commit(repo, "base")
    src = repo / "packages/lib/src"
    (src / "index").mkdir()
    (src / "index.ts").rename(src / "index/index.ts")
    head = _commit(repo, "move")
    log = _run(tmp_path, repo, base, head)
    generated = "packages/lib/examples/tsconfig.scip.json"
    assert _targets(_runs(log)) == ["packages/lib", generated]
    examples = _indexed_tsconfigs(tmp_path)[generated]
    assert examples["compilerOptions"]["paths"] == {"@x/lib": ["../src/index/index.ts"]}
    assert "--changed-files" not in _convert_args(log)
    assert "--full" in _convert_args(log)


def test_umbrella_root_is_indexed_as_member_projects(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    runs = _runs(log)
    assert _targets(runs) == ["packages/app", "packages/lib"]
    assert all("--pnpm-workspaces" not in run and "--infer-tsconfig" not in run for run in runs)


def test_delta_indexes_only_the_project_that_changed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "touch app")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]


@pytest.mark.parametrize("named", [False, True], ids=["umbrella", "named"])
def test_an_upper_case_typescript_suffix_selects_its_project(tmp_path: Path, named: bool) -> None:
    """The window lists `A.TS`, as the tier's watermark vouches for it in any case, so the
    project filter reads the same suffix as TypeScript and selects the project that owns
    it, whether the umbrella root names its members or SCIP_TS_PROJECTS does."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/A.TS").write_text("export const a = 2;\n")
    head = _commit(repo, "upper-case suffix")
    env = {"SCIP_TS_PROJECTS": "packages/app packages/lib"} if named else None
    log = _run(tmp_path, repo, base, head, env)
    assert _targets(_runs(log)) == ["packages/app"]


def _failed(log: str) -> list[str]:
    return [line.split("\t", 1)[1] for line in log.splitlines() if line.startswith("failed\t")]


def test_a_failing_member_leaves_the_others_and_lists_its_files(tmp_path: Path) -> None:
    """A full pass: packages/lib's indexer exits non-zero. packages/app's index is
    still merged and converted, and packages/lib's files go to the converter as
    failed, so the server keeps their rows and marks them stale."""
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(tmp_path, repo, "--full", head, {"FAIL_TARGET": "packages/lib"})
    assert proc.returncode == 0, proc.stderr
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    assert "packages/lib failed (exit 1)" in proc.stderr
    assert _failed(log) == ["packages/lib/src/b.ts"]
    assert "--full" in _convert_args(log)


def test_a_member_whose_directory_name_is_one_newline_still_counts_as_a_survivor(
    tmp_path: Path,
) -> None:
    """A member directory is a whole path. A pass whose only member is named by a
    single newline used to report every member failed: the survivor was tracked as a
    newline-separated list and stripped, which erases that name."""
    repo = tmp_path / "repo"
    member = "\n"
    (repo / member / "src").mkdir(parents=True)
    (repo / member / "tsconfig.json").write_text(json.dumps({"include": ["src"]}))
    (repo / member / "src" / "n.ts").write_text("export const n = 1;\n")
    (repo / "tsconfig.json").write_text(json.dumps({"files": [], "references": [{"path": member}]}))
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    proc, _ = _run_status(tmp_path, repo, "--full", head)
    assert "every member failed" not in proc.stderr
    assert proc.returncode == 0, proc.stderr


def test_a_failed_members_file_with_a_tab_in_its_name_is_listed_as_failed(
    tmp_path: Path,
) -> None:
    """git C-quotes a name holding a tab on a line list, and the quoted line names
    no path; `ls-files -z` carries the raw bytes to the merge, so the failed member's
    file still reaches the converter and keeps its rows, marked stale."""
    repo = _repo(tmp_path)
    (repo / "packages/lib/src/a\tb.ts").write_text("export const ab = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tab")
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(tmp_path, repo, "--full", head, {"FAIL_TARGET": "packages/lib"})
    assert proc.returncode == 0, proc.stderr
    assert _failed(log) == ["packages/lib/src/a\tb.ts", "packages/lib/src/b.ts"]


def test_a_full_pass_lists_a_failed_file_whose_name_holds_a_tab(tmp_path: Path) -> None:
    """The skip record survives the whole way: `ls-files -z` names the file, the
    merge writes the failed list NUL-separated, and the real converter lists the file
    as skipped, so the server keeps its rows and marks them stale."""
    repo = _repo(tmp_path)
    (repo / "packages/lib/src/a\tb.ts").write_text("export const ab = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tab")
    head = _git(repo, "rev-parse", "HEAD")
    proc, _ = _run_status(
        tmp_path, repo, "--full", head, {"FAIL_TARGET": "packages/lib", "REAL_CONVERT": "1"}
    )
    assert proc.returncode == 0, proc.stderr
    delta = json.loads((tmp_path / "delta.json").read_text())
    assert delta["skipped_files"] == [
        "packages/lib/src/a\tb.ts",
        "packages/lib/src/b.ts",
    ]


def test_a_failing_member_in_a_delta_lists_every_file_it_owns(tmp_path: Path) -> None:
    """The converter lists only the window's files as skipped; it needs the rest to
    know which references in the window lost their definition."""
    repo = _repo(tmp_path)
    (repo / "packages/lib/src/c.ts").write_text("export const c = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add c")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    (repo / "packages/lib/src/b.ts").write_text("export const b = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "both")
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(tmp_path, repo, base, head, {"FAIL_TARGET": "packages/lib"})
    assert proc.returncode == 0, proc.stderr
    assert _failed(log) == ["packages/lib/src/b.ts", "packages/lib/src/c.ts"]
    assert "--changed-files" in _convert_args(log)


@pytest.mark.parametrize("rc", [134, 137])
def test_a_member_killed_by_a_signal_fails_the_pass(tmp_path: Path, rc: int) -> None:
    """A V8 heap abort (134) or a SIGKILL (137) says nothing about the member's
    sources: the pass fails, so the watermark stays and the next pass retries it."""
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    env = {"FAIL_TARGET": "packages/lib", "FAIL_RC": str(rc)}
    proc, log = _run_status(tmp_path, repo, "--full", head, env)
    assert proc.returncode == rc
    assert not any(line.startswith("convert") for line in log.splitlines())
    assert not (tmp_path / "delta.json").exists()


def test_a_pass_whose_every_member_failed_fails(tmp_path: Path) -> None:
    """Nothing converted: the pass fails and the watermark stays, as before."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/lib/src/b.ts").write_text("export const b = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "lib")
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(tmp_path, repo, base, head, {"FAIL_TARGET": "packages/lib"})
    assert proc.returncode != 0
    assert not any(line.startswith("convert") for line in log.splitlines())
    assert not (tmp_path / "delta.json").exists()


def test_the_stop_switch_fails_the_pass_on_a_failing_member(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(
        tmp_path,
        repo,
        "--full",
        head,
        {"FAIL_TARGET": "packages/app", "SCIP_STOP_ON_FAILED_DOCUMENT": "1"},
    )
    assert proc.returncode != 0
    assert _targets(_runs(log)) == ["packages/app"]
    assert not (tmp_path / "delta.json").exists()


def test_delta_with_shared_config_indexes_every_member(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "package.json").write_text('{"name": "root", "private": true}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add package")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    (repo / "package.json").write_text('{"name": "root", "private": true, "version": "1.0.0"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "app and package")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]


def test_inline_jsonc_umbrella_is_expanded(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "tsconfig.json").write_text(
        """{
  "files": [], // solution-style
  "compilerOptions": { "paths": { "@/*": ["./src/*"] } },
  "references": [
    { "path": "packages/app" },
    { "path": "packages/lib" },
  ],
}
"""
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "jsonc root")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]


def test_explicit_tsconfig_file_is_passed_to_the_indexer(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app/tsconfig.build.json"}]}
        ),
        "packages/app/tsconfig.build.json": json.dumps(
            {"include": ["src/index.ts"], "compilerOptions": {"strict": True}}
        ),
        "packages/app/src/index.ts": "export const a = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/app/tsconfig.build.json"]
    assert not (repo / "packages/app/tsconfig.scip.json").exists()


def test_delta_with_owned_and_unowned_typescript_indexes_every_member(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "outside.ts").write_text("export const o = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "outside")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    (repo / "outside.ts").write_text("export const o = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "mixed")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]


def test_delta_with_only_an_unowned_typescript_path_runs_no_indexer(tmp_path: Path) -> None:
    """No member owns tools/build.ts, so no member index can hold it. The harness
    runs no indexer, neither the members nor the checkout root, and still writes
    the window's delta."""
    repo = _repo(tmp_path)
    (repo / "tools").mkdir()
    (repo / "tools/build.ts").write_text("export const t = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tools")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "tools/build.ts").write_text("export const t = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit tools")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _runs(log) == []
    assert "--changed-files" in _convert_args(log)
    assert (tmp_path / "delta.json").is_file()


def test_member_path_with_a_space_survives_full_and_delta_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [{"path": "packages/my app"}, {"path": "packages/lib"}],
            }
        ),
        "packages/my app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/my app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/my app", "packages/lib"]

    base = head
    (repo / "packages/my app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "touch spaced")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/my app"]


def test_a_failed_member_whose_name_is_a_token_of_another_is_not_skipped(
    tmp_path: Path,
) -> None:
    """`app` is a word inside `packages/my app`, not the same member.

    Both indexers fail. The failed-member list must hold both names, so the
    converter receives both members' files: a spaced name read as a token of
    another would drop `app`'s paths, and a full pass could retire the
    compiler rows of a member whose indexer failed.
    """
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "packages/my app"},
                    {"path": "app"},
                    {"path": "packages/lib"},
                ],
            }
        ),
        "packages/my app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/my app/src/a.ts": "export const a = 1;\n",
        "app/tsconfig.json": json.dumps({"include": ["src"]}),
        "app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    writer = tmp_path / "scip_writer.py"
    writer.write_text(_SCIP_WRITER)
    # Both names hold "app", so both indexers fail; packages/lib still converts.
    proc, log = _run_status(
        tmp_path,
        repo,
        "--full",
        head,
        {
            "BROKEN_PROJECT": "app",
            "INDEXED": str(tmp_path / "indexed"),
            "MERGED": str(tmp_path / "merged.scip"),
            "SCIP_VENDOR": str(_SCRIPT.parent / "vendor"),
            "SCIP_WRITER": str(writer),
        },
        scip=_FAKE_SCIP_INDEXING,
    )
    assert proc.returncode == 0, proc.stderr
    assert _failed(log) == ["app/src/a.ts", "packages/my app/src/a.ts"]


def test_a_failed_member_is_not_conflated_with_a_line_of_another_members_name(
    tmp_path: Path,
) -> None:
    """`packages/long\\npackages/lib` holds a line that is the member `packages/lib`.

    Both indexers fail. Each is its own member: the failed list carries the files of
    both, so the shorter member's rows are not retired as if it had not failed.
    """
    repo = tmp_path / "repo"
    long_member = "packages/long\npackages/lib"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "packages/app"},
                    {"path": long_member},
                    {"path": "packages/lib"},
                ],
            }
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        f"{long_member}/tsconfig.json": json.dumps({"include": ["src"]}),
        f"{long_member}/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    writer = tmp_path / "scip_writer.py"
    writer.write_text(_SCIP_WRITER)
    # Both names hold "packages/lib", so both indexers fail; packages/app still converts.
    proc, log = _run_status(
        tmp_path,
        repo,
        "--full",
        head,
        {
            "BROKEN_PROJECT": "packages/lib",
            "INDEXED": str(tmp_path / "indexed"),
            "MERGED": str(tmp_path / "merged.scip"),
            "SCIP_VENDOR": str(_SCRIPT.parent / "vendor"),
            "SCIP_WRITER": str(writer),
        },
        scip=_FAKE_SCIP_INDEXING,
    )
    assert proc.returncode == 0, proc.stderr
    # The stub prints a newline in a name as a backslash and an n, so one entry stays on one line.
    assert _failed(log) == ["packages/lib/src/b.ts", "packages/long\\npackages/lib/src/a.ts"]


def test_full_pass_starts_one_indexer_process_per_member(tmp_path: Path) -> None:
    """A full pass must not hand every member to one scip-typescript process.

    The pinned indexer shares its source-file cache across targets in one
    process; isolating runs is what drops that heap between members.
    """
    repo = tmp_path / "repo"
    references = []
    files: dict[str, str] = {}
    names = [f"packages/pkg{i:02d}" for i in range(24)]
    for name in names:
        references.append({"path": name})
        files[f"{name}/tsconfig.json"] = json.dumps({"include": ["src"]})
        files[f"{name}/src/index.ts"] = "export const n = 1;\n"
    files["tsconfig.json"] = json.dumps({"files": [], "references": references})
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    runs = _runs(log)
    assert len(runs) == 24
    assert _targets(runs) == names


def _root_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps({"compilerOptions": {"strict": True}, "include": ["src"]}),
        "src/a.ts": "export const a = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def _project_args(run: list[str]) -> list[str]:
    output_at = run.index("--output")
    return [a for a in run[1:output_at] if not a.startswith("-")]


def test_regular_root_tsconfig_is_indexed_as_the_workspace_on_a_full_pass(tmp_path: Path) -> None:
    repo = _root_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    runs = _runs(log)
    assert len(runs) == 1
    assert runs[0][0] == "index"
    assert _project_args(runs[0]) == []


def test_regular_root_tsconfig_is_indexed_as_the_workspace_on_a_delta(tmp_path: Path) -> None:
    repo = _root_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit a")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    runs = _runs(log)
    assert len(runs) == 1
    assert runs[0][0] == "index"
    assert _project_args(runs[0]) == []


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "config", ["tsconfig.json", "tsconfig.base.json", "package.json", "src/lib/package.json"]
)
def test_a_config_change_of_one_project_converts_its_whole_index(
    tmp_path: Path, config: str
) -> None:
    """A root tsconfig's `paths` alias moves from one target to another: `src/a.ts`, which
    imports through it, did not change, but its call now resolves to the other target. The
    window holds no TypeScript file, so only the config says the index must be converted
    whole; a manifest anywhere in the tree (a package's `exports`) is a config too."""
    repo = _root_repo(tmp_path)
    for rel, text in {
        "src/lib/one.ts": "export function f() {}\n",
        "src/lib/two.ts": "export function f() {}\n",
        "src/a.ts": 'import { f } from "@lib";\nf();\n',
        config: "{}\n",
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    alias = {"compilerOptions": {"baseUrl": ".", "paths": {"@lib": ["src/lib/one.ts"]}}}
    (repo / "tsconfig.json").write_text(json.dumps(alias))
    base = _commit(repo, "alias to one")
    if config == "tsconfig.json":
        alias["compilerOptions"]["paths"] = {"@lib": ["src/lib/two.ts"]}
        (repo / config).write_text(json.dumps(alias))
    else:
        (repo / config).write_text('{"name": "moved"}\n')
    head = _commit(repo, "alias to two")
    log = _run(tmp_path, repo, base, head)
    assert len(_runs(log)) == 1 and _project_args(_runs(log)[0]) == []
    assert (tmp_path / "delta.json").is_file()
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert convert_args[convert_args.index("--base") + 1] == base


def test_an_alias_change_in_the_file_a_tsconfig_link_names_converts_the_whole_index(
    tmp_path: Path,
) -> None:
    """tsconfig.json is a tracked link to `project.json`, which holds the alias: moving it
    changes only `project.json`, and the pass converts the whole index instead of
    reporting no change."""
    repo = _root_repo(tmp_path)
    alias = {"compilerOptions": {"baseUrl": ".", "paths": {"@t": ["src/red.ts"]}}}
    for rel, text in {
        "src/red.ts": "export function f() {}\n",
        "src/blue.ts": "export function f() {}\n",
        "src/consumer.ts": 'import { f } from "@t";\nf();\n',
        "project.json": json.dumps({**alias, "include": ["src"]}),
    }.items():
        (repo / rel).write_text(text)
    (repo / "tsconfig.json").unlink()
    (repo / "tsconfig.json").symlink_to("project.json")
    base = _commit(repo, "alias to red")
    alias["compilerOptions"]["paths"] = {"@t": ["src/blue.ts"]}
    (repo / "project.json").write_text(json.dumps({**alias, "include": ["src"]}))
    head = _commit(repo, "alias to blue")
    log = _run(tmp_path, repo, base, head)
    assert len(_runs(log)) == 1 and _project_args(_runs(log)[0]) == []
    assert (tmp_path / "delta.json").is_file()
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert convert_args[convert_args.index("--base") + 1] == base


@pytest.mark.parametrize(
    ("spec", "path"),
    [
        ("./config/base.json", "config/base.json"),
        ("@repo/tsconfig/base.json", "packages/tsconfig/base.json"),
    ],
)
def test_an_alias_change_in_a_config_the_root_tsconfig_extends_converts_the_whole_index(
    tmp_path: Path, spec: str, path: str
) -> None:
    """The alias lives in a config tsconfig.json extends, under a name no other rule
    counts as a config, found by a relative path or through a linked workspace package
    under node_modules. Moving the alias changes only that file."""
    repo = _root_repo(tmp_path)
    for rel, text in {
        "src/lib/one.ts": "export function f() {}\n",
        "src/lib/two.ts": "export function f() {}\n",
        "src/a.ts": 'import { f } from "@lib";\nf();\n',
        ".gitignore": "node_modules/\n",
        "tsconfig.json": json.dumps({"extends": spec, "include": ["src"]}),
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    if spec.startswith("@"):
        (repo / "node_modules/@repo").mkdir(parents=True)
        (repo / "node_modules/@repo/tsconfig").symlink_to(repo / Path(path).parent)
    root = "/".join([".."] * path.count("/"))
    alias = {"compilerOptions": {"baseUrl": root, "paths": {"@lib": ["src/lib/one.ts"]}}}
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(json.dumps(alias))
    base = _commit(repo, "alias to one")
    alias["compilerOptions"]["paths"] = {"@lib": ["src/lib/two.ts"]}
    (repo / path).write_text(json.dumps(alias))
    head = _commit(repo, "alias to two")
    log = _run(tmp_path, repo, base, head)
    assert len(_runs(log)) == 1 and _project_args(_runs(log)[0]) == []
    assert (tmp_path / "delta.json").is_file()
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert convert_args[convert_args.index("--base") + 1] == base


def test_deleting_a_config_the_root_tsconfig_still_extends_converts_the_whole_index(
    tmp_path: Path,
) -> None:
    """The window deletes `config/base.json`, which held the alias, and leaves the
    `extends` entry that names it: the pass runs the indexer, which cannot load the
    tsconfig and fails the pass, instead of taking the no-change exit that moves the
    watermark. The fake indexer here does not read the config."""
    repo = _root_repo(tmp_path)
    for rel, text in {
        "src/lib/one.ts": "export function f() {}\n",
        "src/a.ts": 'import { f } from "@lib";\nf();\n',
        "tsconfig.json": json.dumps({"extends": "./config/base.json", "include": ["src"]}),
        "config/base.json": json.dumps(
            {"compilerOptions": {"baseUrl": "..", "paths": {"@lib": ["src/lib/one.ts"]}}}
        ),
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    base = _commit(repo, "alias in a base config")
    (repo / "config/base.json").unlink()
    head = _commit(repo, "drop the base config")
    log = _run(tmp_path, repo, base, head)
    assert len(_runs(log)) == 1 and _project_args(_runs(log)[0]) == []
    assert (tmp_path / "delta.json").is_file()
    assert "--changed-files" not in _convert_args(log)


def test_a_jsconfig_change_of_a_member_named_by_it_reindexes_that_member(
    tmp_path: Path,
) -> None:
    """An umbrella member named by its jsconfig.json, which scip-typescript reads as that
    project's config: a `paths` alias moved there selects the member and converts its
    whole index, though no TypeScript file changed."""
    repo = _repo(tmp_path)
    (repo / "tsconfig.json").write_text(
        json.dumps(
            {
                "files": [],
                "references": [{"path": "packages/web/jsconfig.json"}, {"path": "packages/lib"}],
            }
        )
    )
    alias = {"compilerOptions": {"baseUrl": ".", "paths": {"@x": ["src/one.js"]}}}
    for rel, text in {
        "packages/web/jsconfig.json": json.dumps({**alias, "include": ["src"]}),
        "packages/web/src/one.js": "export function f() {}\n",
        "packages/web/src/two.js": "export function f() {}\n",
        "packages/web/src/a.js": 'import { f } from "@x";\nf();\n',
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    base = _commit(repo, "web alias to one")
    alias["compilerOptions"]["paths"] = {"@x": ["src/two.js"]}
    (repo / "packages/web/jsconfig.json").write_text(json.dumps({**alias, "include": ["src"]}))
    head = _commit(repo, "web alias to two")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/web/jsconfig.json"]
    assert (tmp_path / "delta.json").is_file()
    assert "--changed-files" not in _convert_args(log)


def test_an_imports_change_in_a_package_json_above_a_member_reindexes_that_member(
    tmp_path: Path,
) -> None:
    """`packages/package.json`, above the member `packages/app`, maps `#shared` for the
    member's files, as the nearest `package.json` scope does: moving its target selects
    that member and converts its whole index, though no TypeScript file changed. The member
    `packages/lib` has a `package.json` of its own, nearer, and is not selected."""
    repo = _repo(tmp_path)
    imports = {"name": "pkgs", "imports": {"#shared": "./app/src/one.js"}}
    for rel, text in {
        "packages/package.json": json.dumps(imports),
        "packages/lib/package.json": json.dumps({"name": "lib"}),
        "packages/app/src/one.ts": "export function f() {}\n",
        "packages/app/src/two.ts": "export function f() {}\n",
    }.items():
        (repo / rel).write_text(text)
    base = _commit(repo, "shared to one")
    imports["imports"] = {"#shared": "./app/src/two.js"}
    (repo / "packages/package.json").write_text(json.dumps(imports))
    head = _commit(repo, "shared to two")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]
    assert "--changed-files" not in _convert_args(log)


@pytest.mark.parametrize("rewrite", ["0", "1"], ids=["linked", "rewrite"])
def test_an_imports_change_in_a_package_json_of_a_listed_file_reindexes_the_member_listing_it(
    tmp_path: Path, rewrite: str
) -> None:
    """`packages/app`, the one member, includes `../shared/src`, whose `use.ts` imports
    `#feature` through `packages/shared/package.json`, in no member's directory and above
    none: moving its target selects `app` and converts its whole index, though no
    TypeScript file changed."""
    repo = tmp_path / "repo"
    manifest = {"name": "@x/shared", "imports": {"#feature": "./src/index.js"}}
    files = {
        "tsconfig.json": json.dumps({"files": [], "references": [{"path": "packages/app"}]}),
        "packages/app/package.json": json.dumps({"name": "@x/app"}),
        "packages/app/tsconfig.json": json.dumps({"include": ["../shared/src"]}),
        "packages/shared/package.json": json.dumps(manifest),
        "packages/shared/src/index.ts": "export const f = 1;\n",
        "packages/shared/src/two.ts": "export const f = 2;\n",
        "packages/shared/src/use.ts": 'import { f } from "#feature";\nexport const u = f;\n',
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    base = _commit(repo, "feature to index")
    manifest["imports"] = {"#feature": "./src/two.js"}
    (repo / "packages/shared/package.json").write_text(json.dumps(manifest))
    head = _commit(repo, "feature to two")
    log = _run(tmp_path, repo, base, head, {"SCIP_TS_PATHS": rewrite})
    assert _targets(_runs(log)) == ["packages/app"]
    assert "--changed-files" not in _convert_args(log)


@pytest.mark.parametrize("change", ["edit", "delete"])
@pytest.mark.parametrize("layout", ["umbrella", "workspace"])
def test_a_change_to_a_config_a_member_extends_converts_every_member(
    tmp_path: Path, layout: str, change: str
) -> None:
    """A member's tsconfig extends `config/base.json`, under an umbrella root or in a
    pnpm workspace with no root tsconfig. Moving a resolution option there changes only
    that file: every member's index is converted whole, as for a shared root config.
    Deleting it runs every member too, where the real indexer fails the member that
    still extends it."""
    repo = _repo(tmp_path)
    if layout == "workspace":
        (repo / "tsconfig.json").unlink()
        (repo / "pnpm-workspace.yaml").write_text('packages:\n  - "packages/*"\n')
    (repo / "packages/app/tsconfig.json").write_text(
        json.dumps({"extends": "../../config/base.json", "include": ["src"]})
    )
    (repo / "config").mkdir()
    (repo / "config/base.json").write_text('{"compilerOptions": {"moduleResolution": "node"}}')
    base = _commit(repo, "base config")
    if change == "delete":
        (repo / "config/base.json").unlink()
    else:
        (repo / "config/base.json").write_text(
            '{"compilerOptions": {"moduleResolution": "bundler"}}'
        )
    head = _commit(repo, "resolve as a bundler")
    log = _run(tmp_path, repo, base, head)
    runs = _runs(log)
    if layout == "umbrella":
        assert _targets(runs) == ["packages/app", "packages/lib"]
    else:
        assert len(runs) == 1 and "--pnpm-workspaces" in runs[0]
    assert (tmp_path / "delta.json").is_file()
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert convert_args[convert_args.index("--base") + 1] == base


@pytest.mark.parametrize("link", ["base", "x" * 300], ids=["loop", "name-too-long"])
@pytest.mark.parametrize("layout", ["umbrella", "root"])
def test_a_change_to_the_config_read_past_a_link_it_cannot_stat_converts_the_index(
    tmp_path: Path, layout: str, link: str
) -> None:
    """A tsconfig extends `config/base`, a link to itself or to a name too long for the
    filesystem, which TypeScript passes over to read `config/base.json`. A window that
    edits only that file converts every member, or the root project's whole index. The
    root's named package.json lists it as a workspace package, so the paths step reads
    the chain too."""
    repo = _repo(tmp_path) if layout == "umbrella" else _root_repo(tmp_path)
    tsconfig, spec = (
        ("packages/app/tsconfig.json", "../../config/base")
        if layout == "umbrella"
        else ("tsconfig.json", "./config/base")
    )
    (repo / tsconfig).write_text(json.dumps({"extends": spec, "include": ["src"]}))
    (repo / "package.json").write_text('{"name": "root", "private": true}\n')
    (repo / "config").mkdir()
    (repo / "config/base").symlink_to(link)
    (repo / "config/base.json").write_text('{"compilerOptions": {"moduleResolution": "node"}}')
    base = _commit(repo, "base config")
    (repo / "config/base.json").write_text('{"compilerOptions": {"moduleResolution": "bundler"}}')
    head = _commit(repo, "resolve as a bundler")
    log = _run(tmp_path, repo, base, head)
    runs = _runs(log)
    if layout == "umbrella":
        assert _targets(runs) == ["packages/app", "packages/lib"]
    else:
        assert len(runs) == 1 and _project_args(runs[0]) == []
    assert (tmp_path / "delta.json").is_file()
    assert "--changed-files" not in _convert_args(log)


@pytest.mark.parametrize("layout", ["umbrella", "root", "named"])
def test_a_change_to_a_config_a_project_named_by_another_file_extends_converts_the_index(
    tmp_path: Path, layout: str
) -> None:
    """The indexer reads a project through `packages/app/project.json`: a reference of the
    umbrella root or of the root project, or a project SCIP_TS_PROJECTS names. That file
    extends `base.json`, and a window that moves only an alias there converts every
    member, the root project's own files among them, instead of reporting no change."""
    repo = _repo(tmp_path) if layout == "umbrella" else _root_repo(tmp_path)
    alias = {"compilerOptions": {"baseUrl": "src", "paths": {"@x": ["one.ts"]}}}
    if layout == "umbrella":
        references = [{"path": "packages/app/project.json"}, {"path": "packages/lib"}]
        (repo / "tsconfig.json").write_text(json.dumps({"files": [], "references": references}))
    elif layout == "root":
        root = {"include": ["src"], "references": [{"path": "./packages/app/project.json"}]}
        (repo / "tsconfig.json").write_text(json.dumps(root))
    for rel, text in {
        "packages/app/project.json": json.dumps({"extends": "./base.json", "include": ["src"]}),
        "packages/app/base.json": json.dumps(alias),
        "packages/app/src/one.ts": "export function f() {}\n",
        "packages/app/src/two.ts": "export function f() {}\n",
        "packages/app/src/a.ts": 'import { f } from "@x";\nf();\n',
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    base = _commit(repo, "alias to one")
    alias["compilerOptions"]["paths"] = {"@x": ["two.ts"]}
    (repo / "packages/app/base.json").write_text(json.dumps(alias))
    head = _commit(repo, "alias to two")
    env = {"SCIP_TS_PROJECTS": "packages/app/project.json"} if layout == "named" else None
    log = _run(tmp_path, repo, base, head, env)
    runs = _runs(log)
    if layout == "umbrella":
        assert _targets(runs) == ["packages/app/project.json", "packages/lib"]
    elif layout == "named":
        assert _targets(runs) == ["packages/app/project.json"]
    else:  # the reference, then a member of the root's own files (`discover`)
        assert len(runs) == 2 and _targets(runs)[0] == "packages/app/project.json"
    assert (tmp_path / "delta.json").is_file()
    assert "--changed-files" not in _convert_args(log)


def test_a_non_config_change_of_one_project_writes_no_delta(tmp_path: Path) -> None:
    repo = _root_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("hello\n")
    log = _run(tmp_path, repo, base, _commit(repo, "readme"))
    assert _runs(log) == []
    assert not (tmp_path / "delta.json").exists()


def test_delta_config_only_reindexes_every_member(tmp_path: Path) -> None:
    """A root package.json change must still index members and write a delta."""
    repo = _repo(tmp_path)
    (repo / "package.json").write_text('{"name": "root", "private": true}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add package")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "package.json").write_text('{"name": "root", "private": true, "version": "1.0.0"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "bump version")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    assert (tmp_path / "delta.json").is_file()
    convert_lines = [line for line in log.splitlines() if line.startswith("convert")]
    assert convert_lines, log
    convert_args = convert_lines[-1].split("\t")[1:]
    assert "--changed-files" not in convert_args
    assert "--deleted-files" not in convert_args
    assert "--base" in convert_args


def test_delta_with_only_an_unrelated_non_ts_change_skips_the_indexer(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path)
    (repo / "README.md").write_text("hello\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "readme")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("hello world\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit readme")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _runs(log) == []
    assert not (tmp_path / "delta.json").exists()


def _convert_args(log: str) -> list[str]:
    convert_lines = [line for line in log.splitlines() if line.startswith("convert")]
    assert convert_lines, log
    return convert_lines[-1].split("\t")[1:]


def test_mixed_window_converts_full_member_indexes_and_keeps_deletions(
    tmp_path: Path,
) -> None:
    """A root package.json plus a TypeScript edit must not pass --changed-files.

    Both members are indexed because resolution may have changed. The converter
    still receives TypeScript deletions so those rows drop out.
    """
    repo = _repo(tmp_path)
    (repo / "package.json").write_text('{"name": "root", "private": true}\n')
    (repo / "packages/app/src/gone.ts").write_text("export const gone = 1;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add package and gone")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    (repo / "packages/app/src/gone.ts").unlink()
    (repo / "package.json").write_text('{"name": "root", "private": true, "version": "1.0.0"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "mixed window")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert "--base" in convert_args
    assert "--deleted-files" in convert_args


def test_member_readme_change_skips_the_indexer(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    readme = repo / "packages/app/README.md"
    readme.write_text("hello\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add member readme")
    base = _git(repo, "rev-parse", "HEAD")
    readme.write_text("hello world\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit member readme")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _runs(log) == []
    assert not (tmp_path / "delta.json").exists()


def test_delta_member_tsconfig_only_reindexes_that_member(tmp_path: Path) -> None:
    """A nested tsconfig change must not take the empty-delta early exit."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/tsconfig.json").write_text(json.dumps({"include": ["src", "extra"]}))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "member tsconfig")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]
    assert (tmp_path / "delta.json").is_file()
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert "--base" in convert_args


def test_delta_explicit_json_member_config_only_rebuilds(tmp_path: Path) -> None:
    """A root may name a member by an explicit config that is not a tsconfig
    (a `build.json`). The selector rebuilds that member for its own change,
    so a window holding only that config must set the config-only rebuild:
    the pass converts what it reindexed (no --changed-files window) instead
    of exiting empty and advancing the watermark over a delta never made."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [{"path": "packages/app/build.json"}, {"path": "libs/core"}],
            }
        ),
        "packages/app/build.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "libs/core/tsconfig.json": json.dumps({"include": ["src"]}),
        "libs/core/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/build.json").write_text(json.dumps({"include": ["src", "extra"]}))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "member build.json")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app/build.json"]
    assert (tmp_path / "delta.json").is_file()
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert "--base" in convert_args


def test_mixed_member_tsconfig_and_typescript_converts_full_member_index(
    tmp_path: Path,
) -> None:
    """A member tsconfig plus a TypeScript edit must not pass --changed-files."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/tsconfig.json").write_text(json.dumps({"include": ["src", "extra"]}))
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "member config and ts")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert "--base" in convert_args


def test_unowned_package_json_skips_the_indexer(tmp_path: Path) -> None:
    """A config path no member owns must not reindex the full member set."""
    repo = _repo(tmp_path)
    other = repo / "tools/cli/package.json"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text('{"name": "cli"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "add unowned package")
    base = _git(repo, "rev-parse", "HEAD")
    other.write_text('{"name": "cli", "version": "1.0.0"}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "edit unowned package")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _runs(log) == []
    assert not (tmp_path / "delta.json").exists()


def test_umbrella_member_keeps_aliases_inherited_from_a_base_tsconfig(tmp_path: Path) -> None:
    """The rewrite adds workspace paths to the aliases a member inherits.

    `app` extends a base whose `baseUrl` and `paths` map `@local/internal`.
    A `paths` written into `app` replaces the inherited one, so the rewrite
    must carry the inherited aliases over and must not replace the inherited
    `baseUrl`, against which the added paths are written.
    """
    repo = tmp_path / "repo"
    files = {
        "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "tsconfig.base.json": json.dumps(
            {
                "compilerOptions": {
                    "baseUrl": ".",
                    "paths": {"@local/internal": ["internal/index.ts"]},
                }
            }
        ),
        "internal/index.ts": "export const i = 1;\n",
        "packages/app/package.json": json.dumps({"name": "@x/app"}),
        "packages/app/tsconfig.json": json.dumps(
            {"extends": "../../tsconfig.base.json", "include": ["src"]}
        ),
        "packages/app/src/a.ts": (
            'import { b } from "@x/lib";\nimport { i } from "@local/internal";\n'
            "export const a = b + i;\n"
        ),
        "packages/lib/package.json": json.dumps(
            {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
        ),
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/index.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    _run(tmp_path, repo, "--full", head)
    options = _indexed_tsconfigs(tmp_path)["packages/app"]["compilerOptions"]
    assert options["paths"] == {
        "@x/lib": ["packages/lib/src/index.ts"],
        "@local/internal": ["internal/index.ts"],
    }
    assert "baseUrl" not in options


def test_umbrella_member_named_by_its_config_file_gets_the_paths(tmp_path: Path) -> None:
    """An umbrella reference to `packages/app/tsconfig.build.json` is indexed
    through that file, so the rewrite must land there, not in the package's
    `tsconfig.json`, and the restore must undo that same file."""
    repo = tmp_path / "repo"
    build = {"compilerOptions": {"strict": True}, "include": ["src"]}
    files = {
        "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "packages/app/tsconfig.build.json"},
                    {"path": "packages/lib"},
                ],
            }
        ),
        "packages/app/package.json": json.dumps({"name": "@x/app"}),
        # not referenced by the umbrella, so not the config the indexer reads
        "packages/app/tsconfig.json": json.dumps({"include": ["src", "test"]}),
        "packages/app/tsconfig.build.json": json.dumps(build),
        "packages/app/src/a.ts": 'import { b } from "@x/lib";\nexport const a = b;\n',
        "packages/lib/package.json": json.dumps(
            {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
        ),
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/index.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/app/tsconfig.build.json", "packages/lib"]
    indexed = _indexed_tsconfigs(tmp_path)
    assert indexed["packages/app/tsconfig.build.json"]["compilerOptions"] == {
        "strict": True,
        "paths": {"@x/lib": ["../lib/src/index.ts"]},
    }
    assert indexed["packages/app/tsconfig.json"] == {"include": ["src", "test"]}
    # Every file the rewrite touched is back, and no backup is left behind.
    assert _git(repo, "status", "--porcelain", "--ignored", "--untracked-files=all") == ""


def test_a_paths_rewrite_that_stops_partway_is_undone(tmp_path: Path) -> None:
    """The rewrite patches `packages/app/tsconfig.json`, a link, and then stops at
    `packages/lib/tsconfig.json`, whose `compilerOptions` is no object. The run fails, and
    the checkout is as it was: the link is a link again, with no backup beside it."""
    repo = tmp_path / "repo"
    files = {
        "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/package.json": json.dumps(
            {"name": "@x/app", "exports": {".": "./dist/index.js"}}
        ),
        "packages/app/tsconfig.src.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": 'import { b } from "@x/lib";\nexport const a = b;\n',
        "packages/lib/package.json": json.dumps(
            {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
        ),
        "packages/lib/tsconfig.json": json.dumps({"compilerOptions": "strict"}),
        "packages/lib/src/index.ts": 'import type {} from "@x/app";\nexport const b = 1;\n',
        "packages/app/src/index.ts": "export {};\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    (repo / "packages/app/tsconfig.json").symlink_to("tsconfig.src.json")
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    proc, _log = _run_status(tmp_path, repo, "--full", head)
    assert proc.returncode != 0
    assert "packages/app/tsconfig.json: +1 paths" in proc.stderr
    assert (repo / "packages/app/tsconfig.json").is_symlink()
    assert _git(repo, "status", "--porcelain", "--ignored", "--untracked-files=all") == ""


def test_umbrella_member_without_a_tsconfig_gets_the_paths_in_its_generated_one(
    tmp_path: Path,
) -> None:
    """A member directory with no `tsconfig.json` is indexed through the
    `tsconfig.scip.json` the harness writes, so the rewrite must reach that
    file too, and the file must be gone again afterwards."""
    repo = tmp_path / "repo"
    files = {
        "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/package.json": json.dumps({"name": "@x/app"}),
        "packages/app/src/a.ts": 'import { b } from "@x/lib";\nexport const a = b;\n',
        "packages/lib/package.json": json.dumps(
            {"name": "@x/lib", "exports": {".": "./dist/index.js"}}
        ),
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/index.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _targets(_runs(log)) == ["packages/app/tsconfig.scip.json", "packages/lib"]
    generated = _indexed_tsconfigs(tmp_path)["packages/app/tsconfig.scip.json"]
    assert generated["compilerOptions"]["paths"] == {"@x/lib": ["../lib/src/index.ts"]}
    # The generated config and its backup are gone, and the tree is as committed.
    assert _git(repo, "status", "--porcelain", "--ignored", "--untracked-files=all") == ""


def _commit_tree_files(repo: Path, parent: str, files: dict[bytes, bytes]) -> str:
    """Commit `files` on top of `parent` with Git plumbing and return the new sha.

    Nothing is written to the working tree, so a name that is not valid UTF-8
    reaches Git without the filesystem (macOS rejects it) having to create it.
    """
    for name, content in files.items():
        blob = subprocess.run(
            ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
            input=content,
            check=True,
            capture_output=True,
        ).stdout.strip()
        entry = b"100644," + blob + b"," + name
        _git(repo, "update-index", "--add", "--cacheinfo", os.fsdecode(entry))
    tree = _git(repo, "write-tree")
    return _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit-tree",
        tree,
        "-p",
        parent,
        "-m",
        "latin-1 name",
    )


def test_delta_with_a_non_utf8_file_name_in_the_window(tmp_path: Path) -> None:
    """git prints a name as the tree stores it; a Latin-1 byte must not fail the pass."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    head = _commit_tree_files(
        repo,
        base,
        {
            b"packages/app/src/a.ts": b"export const a = 2;\n",
            b"packages/lib/caf\xe9.md": b"notes\n",
        },
    )
    window = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotePath=false", "diff", "--name-only", base, head],
        check=True,
        capture_output=True,
    ).stdout
    assert b"packages/lib/caf\xe9.md" in window.split(b"\n")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]


def _closure_repo(tmp_path: Path) -> Path:
    """`app` references `lib`, a member, and `app/tools`, which no member names."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/tsconfig.json": json.dumps(
            {"include": ["src"], "references": [{"path": "../lib"}, {"path": "./tools"}]}
        ),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/app/tools/tsconfig.json": json.dumps({"include": ["*.ts"]}),
        "packages/app/tools/t.ts": "export const t = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def _run_indexing(
    tmp_path: Path,
    repo: Path,
    base: str,
    head: str,
    kill_project: str = "",
    broken_project: str = "",
) -> tuple[list[str], set[str]]:
    """Run the harness with an indexer that follows references; return the
    tsconfig of every project indexed, in order, and the merged documents.
    The indexer exits 137 after its report line for a target containing `kill_project`;
    for one containing `broken_project` it prints a TypeScript error, then the report, and exits 1."""
    import sys

    vendor = _SCRIPT.parent / "vendor"
    writer = tmp_path / "scip_writer.py"
    writer.write_text(_SCIP_WRITER)
    indexed = tmp_path / "indexed"
    indexed.unlink(missing_ok=True)
    merged = tmp_path / "merged.scip"
    merged.unlink(missing_ok=True)
    _run(
        tmp_path,
        repo,
        base,
        head,
        scip=_FAKE_SCIP_INDEXING,
        extra_env={
            "BROKEN_PROJECT": broken_project,
            "INDEXED": str(indexed),
            "KILL_PROJECT": kill_project,
            "MERGED": str(merged),
            "SCIP_VENDOR": str(vendor),
            "SCIP_WRITER": str(writer),
        },
    )
    sys.path.insert(0, str(vendor))
    import scip_pb2

    index = scip_pb2.Index()
    index.ParseFromString(merged.read_bytes())
    # A generated config has a fresh name on every pass.
    indexed_configs = [
        re.sub(r"\.scip-norefs\.\w{8}\.", ".scip-norefs.*.", line)
        for line in indexed.read_text().splitlines()
    ]
    return indexed_configs, {doc.relative_path for doc in index.documents}


def test_full_pass_indexes_each_project_of_a_shared_closure_once(tmp_path: Path) -> None:
    """One process per member indexed `lib` twice, once inside `app`'s process.
    Each project is indexed once and the merge keeps the same documents."""
    repo = _closure_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    indexed, documents = _run_indexing(tmp_path, repo, "--full", head)
    assert sorted(indexed) == [
        "packages/app/.scip-norefs.*.tsconfig.json",
        "packages/app/tools/tsconfig.json",
        "packages/lib/tsconfig.json",
    ]
    assert documents == {
        "packages/app/indexed.ts",
        "packages/app/tools/indexed.ts",
        "packages/lib/indexed.ts",
    }
    assert _git(repo, "status", "--porcelain", "--ignored") == ""


def test_delta_indexes_the_closure_of_the_selected_member_only(tmp_path: Path) -> None:
    """An edit in `app` runs `app` and `tools`. `lib` does not run: its files
    lie in packages/lib, so the merge drops them for `app`, as it dropped the
    copies `app`'s own process made."""
    repo = _closure_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "touch app")
    head = _git(repo, "rev-parse", "HEAD")
    indexed, documents = _run_indexing(tmp_path, repo, base, head)
    assert sorted(indexed) == [
        "packages/app/.scip-norefs.*.tsconfig.json",
        "packages/app/tools/tsconfig.json",
    ]
    assert documents == {"packages/app/indexed.ts", "packages/app/tools/indexed.ts"}

    base = head
    (repo / "packages/lib/src/b.ts").write_text("export const b = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "touch lib")
    head = _git(repo, "rev-parse", "HEAD")
    indexed, documents = _run_indexing(tmp_path, repo, base, head)
    assert indexed == ["packages/lib/tsconfig.json"]
    assert documents == {"packages/lib/indexed.ts"}


def test_a_referenced_project_that_matches_no_file_does_not_fail_the_pass(
    tmp_path: Path,
) -> None:
    """Inside `app`'s process the empty `shared` was harmless: `app`'s own
    documents kept the count above zero. Run alone, scip-typescript 0.4.0
    exits 1 and deletes its output; the pass reads that run as empty."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps({"files": [], "references": [{"path": "packages/app"}]}),
        "packages/app/tsconfig.json": json.dumps(
            {"include": ["src"], "references": [{"path": "../shared"}]}
        ),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/shared/tsconfig.json": json.dumps({"include": ["../nothing/*.ts"]}),
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    indexed, documents = _run_indexing(tmp_path, repo, "--full", head)
    assert indexed == ["packages/app/.scip-norefs.*.tsconfig.json"]
    assert documents == {"packages/app/indexed.ts"}
    assert _git(repo, "status", "--porcelain", "--ignored") == ""


def test_an_alias_change_in_a_tsconfig_a_member_references_outside_it_converts_every_member(
    tmp_path: Path,
) -> None:
    """`app` references `config`, whose tsconfig.json no member owns. Its project holds
    `app`'s consumer.ts, which `app`'s own does not, and both targets of the alias that
    file imports through, so the merge keeps its documents for `app`. A window that moves
    only the alias runs that project and converts every member, instead of selecting
    none."""
    repo = _repo(tmp_path)
    app = {"files": ["src/a.ts"], "references": [{"path": "../../config"}]}
    aliases = {"compilerOptions": {"baseUrl": "../packages/app/src", "paths": {"@t": ["red.ts"]}}}
    files = [f"../packages/app/src/{name}.ts" for name in ("consumer", "red", "blue")]
    for rel, text in {
        "packages/app/tsconfig.json": json.dumps(app),
        "packages/app/src/consumer.ts": 'import { f } from "@t";\nf();\n',
        "packages/app/src/red.ts": "export function f() {}\n",
        "packages/app/src/blue.ts": "export function f() {}\n",
        "config/tsconfig.json": json.dumps({**aliases, "files": files}),
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    base = _commit(repo, "alias to red")
    aliases["compilerOptions"]["paths"] = {"@t": ["blue.ts"]}
    (repo / "config/tsconfig.json").write_text(json.dumps({**aliases, "files": files}))
    head = _commit(repo, "alias to blue")
    log = _run(tmp_path, repo, base, head)
    runs = _runs(log)
    targets = [re.sub(r"\.scip-norefs\.\w{8}\.", ".scip-norefs.*.", t) for t in _targets(runs)]
    assert targets == [
        str(repo / "config"),
        "packages/app/.scip-norefs.*.tsconfig.json",
        "packages/lib",
    ]
    assert (tmp_path / "delta.json").is_file()
    assert "--changed-files" not in _convert_args(log)


def test_a_referenced_indexer_killed_before_its_output_fails_the_pass(tmp_path: Path) -> None:
    """`tools` owns no member and is killed before it writes: the pass fails with
    the indexer's exit status instead of converting an index without `tools`."""
    repo = _closure_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError) as failed:
        _run_indexing(tmp_path, repo, "--full", head, kill_project="tools")
    assert failed.value.returncode == 137
    assert "convert" not in (tmp_path / "calls").read_text()


def test_a_referenced_project_whose_tsconfig_fails_to_load_fails_the_pass(
    tmp_path: Path,
) -> None:
    """scip-typescript prints a config's diagnostics on stdout and skips the project, then
    ends like an empty run: exit 1, the report on stdout, nothing on stderr. Only a stdout
    holding nothing but the report is an empty project, so this pass fails with the exit
    status instead of dropping the project's files."""
    repo = _closure_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError) as failed:
        _run_indexing(tmp_path, repo, "--full", head, broken_project="tools")
    assert failed.value.returncode == 1
    assert "convert" not in (tmp_path / "calls").read_text()


def _shared_errored(
    tmp_path: Path, app: dict[str, Any] | None = None, shared: str | None = None
) -> tuple[Path, str]:
    """The root names `app` and `m1`; `m1` references `shared`, which no member names and
    whose config names an option tsc 5.9.3 rejects (TS5025), and `app` lists
    `../shared/x.ts`, which it owns, as an error-free holder; `app`, and the text of
    `shared`, where given, are those configs instead. `shared` holds view.ts and view.tsx,
    of which tsc lists view.ts."""
    references = [{"path": "app"}, {"path": "m1"}]
    shared = shared or json.dumps({"compilerOptions": {"strictt": True}, "include": ["."]})
    return _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": references}),
            "app/tsconfig.json": json.dumps(app or {"files": ["a.ts", "../shared/x.ts"]}),
            "app/a.ts": "export const a = 1;\n",
            "m1/tsconfig.json": json.dumps(
                {"include": ["."], "references": [{"path": "../shared"}]}
            ),
            "m1/m.ts": "export const m = 1;\n",
            "shared/tsconfig.json": shared,
            "shared/x.ts": "export const x = 1;\n",
            "shared/view.ts": "export const v = 1;\n",
            "shared/view.tsx": "export const v = 2;\n",
        },
    )


# app's config at the base and at the head of a window that leaves x.ts to `shared`
# (`_shared_errored`): it stops naming x.ts in `files`, or the directory of x.ts in
# `include`, or excludes x.ts from that directory
_APP_DROPS: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    "files": ({"files": ["a.ts", "../shared/x.ts"]}, {"files": ["a.ts"]}),
    "include": ({"include": [".", "../shared"]}, {"include": ["."]}),
    "exclude": (
        {"include": [".", "../shared"]},
        {"include": [".", "../shared"], "exclude": ["../shared/x.ts"]},
    ),
}

# shared's config, which tsc 5.9.3 reports a diagnostic for: an option it rejects
# (TS5025), an `extends` that names no file (TS5083), or a missing comma (TS1005), which
# leaves it unparsed, with no file list
_SHARED_REFUSED = {
    "TS5025": json.dumps({"compilerOptions": {"strictt": True}, "include": ["."]}),
    "TS5083": json.dumps({"extends": "./missing.json", "include": ["."]}),
    "TS1005": '{"include": ["."] "compilerOptions": {}}',
}


@pytest.mark.parametrize(
    ("drop", "refused"),
    [
        ("files", "TS5025"),
        ("include", "TS5025"),
        ("exclude", "TS5025"),
        ("files", "TS5083"),
        ("files", "TS1005"),
        ("include", "TS1005"),
    ],
)
def test_a_file_a_config_leaves_to_a_project_whose_config_does_not_load_is_skipped(
    tmp_path: Path, drop: str, refused: str
) -> None:
    """The window drops x.ts from app's config (`_APP_DROPS`), which leaves x.ts, and
    view.ts with the directory, to `shared` (`_shared_errored`), whose config does not load
    (`_SHARED_REFUSED`): its run is known to fail, so the window does not rebuild `m1` for
    it, and rebuilds `app` alone. No run gives the documents of the files it leaves to
    `shared`, so the delta lists them as skipped: they keep the rows app's build wrote,
    marked stale, which the moved watermark would otherwise vouch for. A config that does
    not parse lists no file, so each tracked file below its directory that app's config
    could have listed is skipped, view.tsx with the directory too; `shared/gen.ts`, on
    disk but in no commit, holds no row and is not listed."""
    before, after = _APP_DROPS[drop]
    repo, base = _shared_errored(tmp_path, before, _SHARED_REFUSED[refused])
    (repo / "app/tsconfig.json").write_text(json.dumps(after))
    head = _commit(repo, "app drops x.ts")
    (repo / "shared/gen.ts").write_text("export const g = 1;\n")
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert _targets(_runs((tmp_path / "calls").read_text())) == ["app"]
    left = {
        "files": ["shared/x.ts"],
        "include": ["shared/view.ts", "shared/x.ts"],
        "exclude": ["shared/x.ts"],
    }[drop]
    if drop == "include" and refused == "TS1005":
        left = ["shared/view.ts", "shared/view.tsx", "shared/x.ts"]
    assert delta["skipped_files"] == left
    assert not set(left) & set(delta["deleted_files"])
    assert not set(left) & {f["path"] for f in delta["files"]}


@pytest.mark.parametrize("config", ["TS5025", "TS1005"])
@pytest.mark.parametrize("window", ["app drops x.ts", "x.ts deleted too"])
def test_a_file_a_config_leaves_to_a_member_whose_config_does_not_load_is_skipped(
    tmp_path: Path, config: str, window: str
) -> None:
    """The root names `app` and `bad`, whose config names an option tsc 5.9.3 rejects
    (TS5025) or misses a comma (TS1005, unparsed) and lists x.ts and b.ts; `app` lists
    `../bad/x.ts` and owns it, as an error-free holder. The window drops x.ts from app's
    `files`: bad's run is known to fail, so the window rebuilds `app` alone, and x.ts,
    whose document no run gives, is skipped, keeping app's rows, marked stale. Where the
    window also deletes x.ts, which tsc keeps in the list of a `files` entry, it rebuilds
    `bad` for its own deleted file, whose run fails, and x.ts is retired, b.ts skipped."""
    references = [{"path": "app"}, {"path": "bad"}]
    bad = {
        "TS5025": json.dumps({"compilerOptions": {"strictt": True}, "files": ["x.ts", "b.ts"]}),
        "TS1005": '{"files": ["x.ts" "b.ts"]}',
    }[config]
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": references}),
            "app/tsconfig.json": json.dumps({"files": ["a.ts", "../bad/x.ts"]}),
            "app/a.ts": "export const a = 1;\n",
            "bad/tsconfig.json": bad,
            "bad/x.ts": "export const x = 1;\n",
            "bad/b.ts": "export const b = 1;\n",
        },
    )
    (repo / "app/tsconfig.json").write_text(json.dumps({"files": ["a.ts"]}))
    if window == "x.ts deleted too":
        (repo / "bad/x.ts").unlink()
    head = _commit(repo, window)
    delta = _compiled_delta(tmp_path, repo, base, head)
    runs = _targets(_runs((tmp_path / "calls").read_text()))
    if window == "app drops x.ts":
        assert runs == ["app"]
        assert (delta["deleted_files"], delta["skipped_files"]) == ([], ["bad/x.ts"])
    else:
        assert runs == ["app", "bad"]
        assert (delta["deleted_files"], delta["skipped_files"]) == (["bad/x.ts"], ["bad/b.ts"])


def test_a_changed_config_whose_project_does_not_load_skips_its_own_files_by_its_run(
    tmp_path: Path,
) -> None:
    """`bad`'s config names an option tsc 5.9.3 rejects (TS5025) and lists x.ts and b.ts;
    `app` lists `../bad/x.ts` and owns it, as an error-free holder. The window edits bad's
    config, which still does not load, and app's a.ts: no project takes a file from `bad`,
    and its own b.ts, which no run gives either, is not refused, as bad's run, rebuilt for
    its own config, fails and lists it as skipped, kept and marked stale; x.ts comes from
    app's run."""
    references = [{"path": "app"}, {"path": "bad"}]
    bad = {"compilerOptions": {"strictt": True}, "files": ["x.ts", "b.ts"]}
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": references}),
            "app/tsconfig.json": json.dumps({"files": ["a.ts", "../bad/x.ts"]}),
            "app/a.ts": "export const a = 1;\n",
            "bad/tsconfig.json": json.dumps(bad),
            "bad/x.ts": "export const x = 1;\n",
            "bad/b.ts": "export const b = 1;\n",
        },
    )
    bad["compilerOptions"]["strict"] = True
    (repo / "bad/tsconfig.json").write_text(json.dumps(bad))
    (repo / "app/a.ts").write_text("export const a = 2;\n")
    head = _commit(repo, "bad's config and app's a.ts change")
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert _targets(_runs((tmp_path / "calls").read_text())) == ["app", "bad"]
    assert [f["path"] for f in delta["files"]] == ["app/a.ts", "bad/x.ts"]
    assert (delta["deleted_files"], delta["skipped_files"]) == ([], ["bad/b.ts"])


@pytest.mark.parametrize(
    ("gen", "inner"),
    [("gen", "inner"), ("gen", "z"), (":!y", "inner"), ("gen\r", "inner")],
    ids=["gen-inner", "gen-z", "magic-inner", "cr-inner"],
)
def test_a_tsconfig_a_member_with_none_gains_leaves_its_files_to_the_members_below_it(
    tmp_path: Path, gen: str, inner: str
) -> None:
    """`gen` has no tsconfig at the base, so the harness indexed it through one it
    generates, whose run gave q.ts below it, which no list holds: `gen/inner`'s config
    misses a comma (TS1005) and lists nothing, and `gen/z`, with no tsconfig either, sorts
    after `gen`. The window adds gen's tsconfig.json, listing a.ts alone: gen's config at
    the base counts as listing its directory, so q.ts, left to `gen/inner`, whose run
    would fail, is skipped, kept and marked stale, as a full pass at the head skips it,
    and `gen/z` is rebuilt for it, whose run gives its document, as in a full pass. A
    member named `:!y` is read as the directory it names, not as git's pathspec magic, and
    one whose name ends in a carriage return, which git's batch input cannot name, counts
    as held."""
    member = f"{gen}/{inner}"
    files = {
        "app/tsconfig.json": json.dumps({"files": ["a.ts"]}),
        "app/a.ts": "export const a = 1;\n",
        f"{gen}/a.ts": "export const g = 1;\n",
        f"{gen}/package.json": json.dumps({"name": "gen"}),
        f"{member}/q.ts": "export const q = 1;\n",
    }
    if inner == "inner":
        files[f"{member}/tsconfig.json"] = '{"include": ["."] "compilerOptions": {}}'
    else:
        files[f"{member}/package.json"] = json.dumps({"name": "z"})
    repo, base = _layout(tmp_path, files)
    (repo / gen / "tsconfig.json").write_text(json.dumps({"files": ["a.ts"]}))
    head = _commit(repo, "gen gets a tsconfig")
    env = {"SCIP_TS_PROJECTS": f"app {gen} {member}"}
    delta = _compiled_delta(tmp_path, repo, base, head, env)
    runs = _targets(_runs((tmp_path / "calls").read_bytes().decode()))  # a name's CR kept
    q = f"{member}/q.ts"
    if inner == "inner":
        assert runs == [gen]
        assert [f["path"] for f in delta["files"]] == [f"{gen}/a.ts"]
        assert (delta["deleted_files"], delta["skipped_files"]) == ([], [q])
    else:
        assert runs == [gen, f"{member}/tsconfig.scip.json"]
        assert [f["path"] for f in delta["files"]] == [f"{gen}/a.ts", q]
        assert (delta["deleted_files"], delta["skipped_files"]) == ([], [])


@pytest.mark.parametrize("listed", ["gen/sub", "lib"])
@pytest.mark.parametrize("named", ["SCIP_TS_PROJECTS", "the root's references"])
def test_a_tsconfig_a_member_with_none_gains_rebuilds_each_project_listing_into_it(
    tmp_path: Path, named: str, listed: str
) -> None:
    """`a` includes `../gen/sub` or `../lib`, so its list holds q.ts there at both ends. At
    the base `gen` has no tsconfig the commit holds: the harness ran it through one it
    generates, or through one on disk that git did not track, which the tree reads where a
    reference names it, and whose list could hold q.ts, inside its directory or out of it,
    before a's. The window adds gen's tsconfig.json, listing a.ts alone, and rebuilds `a`
    beside `gen`: the delta holds the document of q.ts that a's run gives."""
    files = {
        "a/tsconfig.json": json.dumps({"include": [".", f"../{listed}"]}),
        "a/a.ts": "export const a = 1;\n",
        "gen/a.ts": "export const g = 1;\n",
        "gen/package.json": json.dumps({"name": "gen"}),
        f"{listed}/q.ts": "export const q = 1;\n",
    }
    env = {"SCIP_TS_PROJECTS": "a gen"}
    if named != "SCIP_TS_PROJECTS":
        references = [{"path": "./a"}, {"path": "./gen"}]
        files["tsconfig.json"] = json.dumps({"files": [], "references": references})
        env = {}
    repo, base = _layout(tmp_path, files)
    (repo / "gen/tsconfig.json").write_text(json.dumps({"files": ["a.ts"]}))
    head = _commit(repo, "gen gets a tsconfig")
    delta = _compiled_delta(tmp_path, repo, base, head, env)
    assert _targets(_runs((tmp_path / "calls").read_text())) == ["a", "gen"]
    assert [f["path"] for f in delta["files"]] == sorted(["a/a.ts", "gen/a.ts", f"{listed}/q.ts"])
    assert (delta["deleted_files"], delta["skipped_files"]) == ([], [])


@pytest.mark.parametrize("run", ["passes", "fails"])
def test_a_file_a_member_with_no_tsconfig_does_not_emit_is_retired_or_skipped(
    tmp_path: Path, run: str
) -> None:
    """`app` lists `../pkg/sub/z.js`, which it owns; `pkg` has no tsconfig, and
    `pkg/sub`'s config lists a.ts alone. The window drops z.js from app's `files`, which
    leaves it to no list but pkg's generated one, so it rebuilds `pkg`, whose wildcards
    leave z.js out, as tsc does a `.js` file beside a `.ts` one of its name. No build at
    the head compiles z.js, and a full pass would retire it: so does the window, though
    `pkg/sub`, whose directory holds it, did not run. Where pkg's run fails, z.js and
    z.ts, whose documents only it can give, are skipped, kept and marked stale."""
    app = {"compilerOptions": {"allowJs": True}, "files": ["a.ts", "../pkg/sub/z.js"]}
    repo, base = _layout(
        tmp_path,
        {
            "app/tsconfig.json": json.dumps(app),
            "app/a.ts": "export const a = 1;\n",
            "pkg/sub/tsconfig.json": json.dumps({"files": ["a.ts"]}),
            "pkg/sub/a.ts": "export const s = 1;\n",
            "pkg/sub/z.ts": "export const z = 1;\n",
            "pkg/sub/z.js": "export const z = 2;\n",
        },
    )
    (repo / "app/tsconfig.json").write_text(json.dumps({**app, "files": ["a.ts"]}))
    head = _commit(repo, "app drops z.js")
    env = {"SCIP_TS_PROJECTS": "app pkg pkg/sub"}
    if run == "fails":
        env["BROKEN_PROJECT"] = "pkg/tsconfig.scip.json"
    delta = _compiled_delta(tmp_path, repo, base, head, env)
    assert _targets(_runs((tmp_path / "calls").read_text())) == ["app", "pkg/tsconfig.scip.json"]
    if run == "passes":
        assert [f["path"] for f in delta["files"]] == ["app/a.ts", "pkg/sub/z.ts"]
        assert (delta["deleted_files"], delta["skipped_files"]) == (["pkg/sub/z.js"], [])
    else:
        assert [f["path"] for f in delta["files"]] == ["app/a.ts"]
        skipped = ["pkg/sub/z.js", "pkg/sub/z.ts"]
        assert (delta["deleted_files"], delta["skipped_files"]) == ([], skipped)


@pytest.mark.parametrize("named", ["SCIP_TS_PROJECTS", "the root's references"])
def test_a_file_a_config_leaves_to_a_member_with_no_tsconfig_rebuilds_that_member(
    tmp_path: Path, named: str
) -> None:
    """`app` lists `../gen/y.js`, which it owns, and `gen`, a member named by
    SCIP_TS_PROJECTS or the root's references, has no tsconfig: the harness indexes it
    through a config it generates, which the compiler's file lists do not hold. The window
    drops y.js from app's `files`, which leaves it to no list but gen's generated one, so
    the window rebuilds `gen` beside `app`, and the delta holds the document of y.js that
    gen's run gives, where y.js would keep the rows app's build wrote while `gen` did not
    run."""
    app = {"compilerOptions": {"allowJs": True}, "files": ["a.ts", "../gen/y.js"]}
    files = {
        "app/tsconfig.json": json.dumps(app),
        "app/a.ts": "export const a = 1;\n",
        "gen/y.js": "export const y = 1;\n",
    }
    env = {"SCIP_TS_PROJECTS": "app gen"}
    if named != "SCIP_TS_PROJECTS":
        references = [{"path": "app"}, {"path": "gen"}]
        files["tsconfig.json"] = json.dumps({"files": [], "references": references})
        env = {}
    repo, base = _layout(tmp_path, files)
    (repo / "app/tsconfig.json").write_text(json.dumps({**app, "files": ["a.ts"]}))
    head = _commit(repo, "app drops y.js")
    delta = _compiled_delta(tmp_path, repo, base, head, env)
    assert _targets(_runs((tmp_path / "calls").read_text())) == ["app", "gen/tsconfig.scip.json"]
    assert [f["path"] for f in delta["files"]] == ["app/a.ts", "gen/y.js"]
    assert (delta["deleted_files"], delta["skipped_files"]) == ([], [])


def test_a_file_a_config_leaves_to_a_member_whose_run_fails_is_skipped(tmp_path: Path) -> None:
    """`app` and `lib` both list `../shared/x.ts`, which `app` owns, before `lib` by name.
    The window drops it from app's `files`, which leaves it to `lib`, whose config loads:
    the window rebuilds both, lib's run fails, a run no other member reads, and x.ts is
    skipped with lib's own file, kept and marked stale."""
    references = [{"path": "app"}, {"path": "lib"}]
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": references}),
            "app/tsconfig.json": json.dumps({"files": ["a.ts", "../shared/x.ts"]}),
            "app/a.ts": "export const a = 1;\n",
            "lib/tsconfig.json": json.dumps({"files": ["l.ts", "../shared/x.ts"]}),
            "lib/l.ts": "export const l = 1;\n",
            "shared/x.ts": "export const x = 1;\n",
        },
    )
    (repo / "app/tsconfig.json").write_text(json.dumps({"files": ["a.ts"]}))
    head = _commit(repo, "app drops x.ts")
    delta = _compiled_delta(tmp_path, repo, base, head, {"BROKEN_PROJECT": "lib"})
    assert _targets(_runs((tmp_path / "calls").read_text())) == ["app", "lib"]
    assert [f["path"] for f in delta["files"]] == ["app/a.ts"]
    assert delta["skipped_files"] == ["lib/l.ts", "shared/x.ts"]
    assert delta["deleted_files"] == []


def test_a_file_a_config_leaves_to_a_project_beside_one_whose_config_does_not_load_fails(
    tmp_path: Path,
) -> None:
    """The root names `app` and `m1`; `app` lists a.ts and x.ts, and `lib`, which only m1's
    references reach, lists `../app/x.ts`; `m1` also references `bad`, whose config names
    an option tsc 5.9.3 rejects (TS5025). The window drops x.ts from app's `files`, which
    leaves it to `lib`, a clean project: the window rebuilds `m1`, whose run emits lib's
    documents, and bad's run beside it fails the pass, as an edit of a file of `lib` does,
    with no delta."""
    references = [{"path": "app"}, {"path": "m1"}]
    m1 = {"include": ["."], "references": [{"path": "../lib"}, {"path": "../bad"}]}
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": references}),
            "app/tsconfig.json": json.dumps({"files": ["a.ts", "x.ts"]}),
            "app/a.ts": "export const a = 1;\n",
            "app/x.ts": "export const x = 1;\n",
            "m1/tsconfig.json": json.dumps(m1),
            "m1/m.ts": "export const m = 1;\n",
            "lib/tsconfig.json": json.dumps({"files": ["l.ts", "../app/x.ts"]}),
            "lib/l.ts": "export const l = 1;\n",
            "bad/tsconfig.json": json.dumps({**_STRICTT, "include": ["."]}),
            "bad/b.ts": "export const b = 1;\n",
        },
    )
    (repo / "app/tsconfig.json").write_text(json.dumps({"files": ["a.ts"]}))
    head = _commit(repo, "app drops x.ts")
    proc = _compiled_status(tmp_path, repo, base, head)
    assert proc.returncode == 1
    assert "scip-typescript failed on" in proc.stderr and "/bad" in proc.stderr
    assert not (tmp_path / "delta.json").exists()


def test_a_namesake_a_project_whose_config_does_not_load_lists_fails_the_pass(
    tmp_path: Path,
) -> None:
    """The window deletes shared/view.ts, which gives `shared` (`_shared_errored`) view.tsx
    back: the window rebuilds `m1`, whose walk reaches `shared`, as an edit of a file of
    `shared` does, and the run of `shared`, whose config does not load, fails the pass, as
    a shared project's failure does."""
    repo, base = _shared_errored(tmp_path)
    (repo / "shared/view.ts").unlink()
    head = _commit(repo, "view.ts deleted")
    proc = _compiled_status(tmp_path, repo, base, head)
    assert proc.returncode == 1
    assert "scip-typescript failed on" in proc.stderr
    assert not (tmp_path / "delta.json").exists()


def _sibling_repo(tmp_path: Path) -> Path:
    """`lib` references `app`, the sibling the umbrella also names. `lib`'s run
    drops that reference, so its process reads no document of `app`'s."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/lib"}]}
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps(
            {"include": ["src"], "references": [{"path": "../app"}]}
        ),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def test_a_members_run_that_drops_a_sibling_reference_keeps_its_own_failure(
    tmp_path: Path,
) -> None:
    """`lib` references `app`, and its generated config drops that reference: the
    process reads `lib`'s documents alone, so no other member's delta needs them.
    Its config fails to load and the run exits 1 — `lib`'s failure, not the pass's:
    `app`'s index is merged and converted, and `lib`'s files go to the converter as
    failed, so the server keeps their rows and marks them stale."""
    repo = _sibling_repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    vendor = _SCRIPT.parent / "vendor"
    writer = tmp_path / "scip_writer.py"
    writer.write_text(_SCIP_WRITER)
    indexed = tmp_path / "indexed"
    merged = tmp_path / "merged.scip"
    proc, log = _run_status(
        tmp_path,
        repo,
        "--full",
        head,
        scip=_FAKE_SCIP_INDEXING,
        extra_env={
            "BROKEN_PROJECT": "packages/lib",
            "INDEXED": str(indexed),
            "MERGED": str(merged),
            "SCIP_VENDOR": str(vendor),
            "SCIP_WRITER": str(writer),
        },
    )
    assert proc.returncode == 0, proc.stderr
    assert indexed.read_text().splitlines() == ["packages/app/tsconfig.json"]
    assert _failed(log) == ["packages/lib/src/b.ts"]
    assert "--full" in _convert_args(log)
    import sys

    sys.path.insert(0, str(vendor))
    import scip_pb2

    index = scip_pb2.Index()
    index.ParseFromString(merged.read_bytes())
    assert {doc.relative_path for doc in index.documents} == {"packages/app/indexed.ts"}
    assert _git(repo, "status", "--porcelain", "--ignored") == ""


def test_a_tracked_file_with_the_generated_config_name_is_left_as_it_is(
    tmp_path: Path,
) -> None:
    repo = _closure_repo(tmp_path)
    tracked = repo / "packages/app/.scip-norefs.tsconfig.json"
    tracked.write_text('{"compilerOptions": {"strict": true}}\n')
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "tracked")
    head = _git(repo, "rev-parse", "HEAD")
    _, documents = _run_indexing(tmp_path, repo, "--full", head)
    assert tracked.read_bytes() == b'{"compilerOptions": {"strict": true}}\n'
    assert _git(repo, "status", "--porcelain", "--ignored") == ""
    assert documents == {
        "packages/app/indexed.ts",
        "packages/app/tools/indexed.ts",
        "packages/lib/indexed.ts",
    }


def _plan_targets(log: str) -> list[str]:
    """Each indexer run's target, read from its raw line: `run\tindex\t<target>\t--output\t<file>`.

    `_targets` splits the line on tabs, which is what the harness's own reader must not do
    to a path; this reader takes everything between the record kind and `--output` whole.
    """
    return [m.group(1) for m in re.finditer(r"^run\tindex\t(.*)\t--output\t", log, re.M)]


def test_a_member_directory_holding_a_tab_is_indexed_whole(tmp_path: Path) -> None:
    """The plan's fields are NUL-separated, so a member directory with a tab in its name
    reaches the indexer as one target and its rows land.

    Read as tab-separated fields, `packages/li<TAB>b` is cut at the tab: the indexer runs
    `packages/li`, the delta exits successfully and carries no skip record for the member,
    and the worker retires the compiler rows the member held.
    """
    repo = tmp_path / "repo"
    member = "packages/li\tb"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": member}]}
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        f"{member}/tsconfig.json": json.dumps({"include": ["src"]}),
        f"{member}/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, "--full", head)
    assert _plan_targets(log) == ["packages/app", member]


# Indexes like scip-typescript 0.4.0 at the level of files: each target, after the
# projects it references, writes one document for each of its project's root files, the
# `files` list and each `include` directory's TypeScript files (the project's directory
# when it names neither), as `indexSingleProject` indexes `config.fileNames` alone. A
# config's `extends` is read beneath it, without its references. `--pnpm-workspaces`
# targets each `packages/*` directory with a tsconfig.json. A config with the option
# `strictt`, or one that extends a missing file, does not load: as `loadConfigFile` does,
# its diagnostic goes to stdout and neither the project nor its references are indexed,
# and the process still exits 0 once another project wrote a document. An `exclude`
# entry drops the files under it, and `SCIP_OCCURRENCES` names a JSON file that maps a
# document's path to the occurrences it holds (`range`, `symbol`, `roles`, `enclosing`).
_FILES_WRITER = """
import fnmatch, glob, json, os, sys
sys.path.insert(0, os.environ["SCIP_VENDOR"])
import scip_pb2

SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
# a wildcard keeps one file of a name, the first of these, as tsc does, though a `.d.ts`
# file takes no `.js` or `.jsx` one out
FIRST = (".ts", ".tsx", ".d.ts", ".js", ".jsx")
args = sys.argv[2:]
out = args[args.index("--output") + 1]
targets = [a for a in args[: args.index("--output")] if not a.startswith("-")] or ["."]
if "--pnpm-workspaces" in args:
    targets = sorted(os.path.dirname(c) for c in glob.glob("packages/*/tsconfig.json"))
index = scip_pb2.Index()
seen = set()

class NotLoaded(Exception):
    pass

def load(config):
    data = json.load(open(config))
    if "strictt" in data.get("compilerOptions", {}):
        raise NotLoaded("error TS5025: Unknown compiler option 'strictt'. Did you mean 'strict'?")
    if "extends" in data:
        spec = data["extends"].replace("\\\\", "/")
        extended = os.path.join(os.path.dirname(config), spec)
        if not spec.startswith("."):  # a package, from the nearest node_modules above
            above = [os.path.dirname(os.path.abspath(config))]
            while above[-1] != os.path.dirname(above[-1]):
                above.append(os.path.dirname(above[-1]))
            found = [os.path.join(d, "node_modules", spec) for d in above]
            extended = next((f for f in found if os.path.isfile(f)), spec)
        if not os.path.isfile(extended):
            raise NotLoaded(f"error TS5083: Cannot read file '{os.path.abspath(extended)}'.")
        base = load(extended)
        base.pop("references", None)
        data = {**base, **{k: v for k, v in data.items() if k != "extends"}}
    return data

def entries(data, key, default=()):
    # tsc reads a backslash in a path as a `/`
    return [entry.replace("\\\\", "/") for entry in data.get(key, default)]

def roots(config, data):
    base = os.path.dirname(config)
    for name in entries(data, "files"):
        yield os.path.join(base, name)
    excluded = [os.path.normpath(os.path.join(base, e)) for e in entries(data, "exclude")]
    for entry in entries(data, "include", [] if "files" in data else ["."]):
        # `**/*.ts`, as the config the harness generates names them: the directory's files
        # of that pattern
        entry, pattern = ("", entry[3:]) if entry.startswith("**/") else (entry, "*")
        for top, dirs, names in os.walk(os.path.join(base, entry)):
            dirs[:] = sorted(d for d in dirs if d not in ("node_modules", ".git"))
            dirs[:] = [d for d in dirs if os.path.normpath(os.path.join(top, d)) not in excluded]
            yield from (
                os.path.join(top, n)
                for n in sorted(names)
                if kept(n, set(names)) and fnmatch.fnmatch(n, pattern)
            )

def kept(name, names):
    ext = ".d.ts" if name.endswith(".d.ts") else os.path.splitext(name)[1]
    if ext not in FIRST:
        return name.endswith(SUFFIXES)
    higher = [e for e in FIRST[: FIRST.index(ext)] if e != ".d.ts"]
    return not any(name[: -len(ext)] + e in names for e in higher)

OCCURRENCES = json.load(open(os.environ["SCIP_OCCURRENCES"])) if os.environ.get("SCIP_OCCURRENCES") else {}

def document(path):
    doc = index.documents.add()
    doc.relative_path = path
    for occ in OCCURRENCES.get(path, []):
        doc.occurrences.add(
            range=occ["range"],
            symbol=occ["symbol"],
            symbol_roles=occ.get("roles", 0),
            enclosing_range=occ.get("enclosing", []),
        )
        if occ.get("roles", 0) & 1:
            doc.symbols.add(symbol=occ["symbol"])

def walk(root):
    path = os.path.abspath(root)
    config = os.path.join(path, "tsconfig.json") if os.path.isdir(path) else path
    if config in seen:
        return
    seen.add(config)
    try:
        data = load(config)
    except NotLoaded as e:
        print(e, end="\\n\\n")
        return
    for ref in data.get("references", []):
        walk(os.path.join(os.path.dirname(config), ref["path"].replace("\\\\", "/")))
    for file in roots(config, data):
        document(os.path.relpath(file))

for target in targets:
    walk(target)
if not index.documents:
    print("error: no files got indexed.")
    sys.exit(1)
open(out, "wb").write(index.SerializeToString())
print(f"done {out}")
"""


def _layout(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    """A repository holding `files`, and its first commit."""
    repo = tmp_path / "repo"
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    return repo, _commit(repo, "init")


def _compiled_status(
    tmp_path: Path, repo: Path, base: str, head: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """The pass over the window with the real converter and an index of each project's
    root files (`_FILES_WRITER`)."""
    writer = tmp_path / "files_writer.py"
    writer.write_text(_FILES_WRITER)
    env = {
        "REAL_CONVERT": "1",
        "SCIP_VENDOR": str(_SCRIPT.parent / "vendor"),
        "SCIP_WRITER": str(writer),
        **(extra_env or {}),
    }
    (tmp_path / "delta.json").unlink(missing_ok=True)
    return _run_status(tmp_path, repo, base, head, env, scip=_FAKE_SCIP_INDEXING)[0]


def _compiled_delta(
    tmp_path: Path, repo: Path, base: str, head: str, extra_env: dict[str, str] | None = None
) -> dict[str, Any]:
    """The delta the real converter writes for the window (`_compiled_status`)."""
    proc = _compiled_status(tmp_path, repo, base, head, extra_env)
    assert proc.returncode == 0, proc.stderr
    return json.loads((tmp_path / "delta.json").read_text())


def test_a_file_a_config_stopped_listing_outside_its_directory_is_retired(tmp_path: Path) -> None:
    """`lib` lists `../app/x.ts`, which `app` never lists, and the window drops it from
    `lib`'s include: scip-typescript emits a document only for a file of its project's list,
    so no build compiles x.ts, and the window, which rebuilds `lib` alone, retires its rows
    and keeps `app/a.ts`'s."""
    references = [{"path": "app"}, {"path": "lib"}]
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": references}),
            "app/tsconfig.json": json.dumps({"files": ["a.ts"]}),
            "app/a.ts": "export const a = 1;\n",
            "app/x.ts": "export const x = 1;\n",
            "lib/tsconfig.json": json.dumps({"include": [".", "../app/x.ts"]}),
            "lib/l.ts": "export const l = 1;\n",
        },
    )
    (repo / "lib/tsconfig.json").write_text(json.dumps({"include": ["."]}))
    head = _commit(repo, "lib stops listing x")
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert delta["deleted_files"] == ["app/x.ts"]


def test_a_config_no_build_reads_runs_no_indexer_beside_a_member_whose_config_does_not_load(
    tmp_path: Path,
) -> None:
    """The root names `app` and `bad`, whose config names an option tsc 5.9.3 rejects
    (TS5025), and the window edits `tools/tsconfig.json` alone, which no reference or
    `extends` reaches: it gives no project a file, so the pass selects no member, runs no
    indexer and ends with no TypeScript change, where rebuilding `bad` alone, whose run
    fails on its config, would fail the pass, every member failed."""
    references = [{"path": "app"}, {"path": "bad"}]
    bad = {"compilerOptions": {"strictt": True}, "files": ["b.ts"]}
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": references}),
            "app/tsconfig.json": json.dumps({"files": ["a.ts"]}),
            "app/a.ts": "export const a = 1;\n",
            "bad/tsconfig.json": json.dumps(bad),
            "bad/b.ts": "export const b = 1;\n",
            "tools/tsconfig.json": json.dumps({"include": ["."]}),
            "tools/x.ts": "export const x = 1;\n",
        },
    )
    (repo / "tools/tsconfig.json").write_text(json.dumps({"include": ["."], "compilerOptions": {}}))
    head = _commit(repo, "a tool's config changes")
    proc = _compiled_status(tmp_path, repo, base, head)
    assert proc.returncode == 0, proc.stderr
    assert "no TypeScript changes" in proc.stdout
    assert not (tmp_path / "calls").exists()  # no indexer and no converter ran


# a member config that takes its options from another and lists `src`, and what the
# shape needs beside it: the config it extends, a package in an ignored node_modules, or
# a tracked link in `src` to a directory of no TypeScript file
_EXTENDED_SHAPES: dict[str, tuple[dict[str, Any], dict[str, str]]] = {
    "relative extends": (
        {"extends": "../tsconfig.base.json", "include": ["src"]},
        {"tsconfig.base.json": json.dumps({"compilerOptions": {"strict": True}})},
    ),
    "package extends": (
        {"extends": "@x/tsconfig/base.json", "include": ["src"]},
        {
            ".gitignore": "node_modules/\n",
            "node_modules/@x/tsconfig/package.json": json.dumps({"name": "@x/tsconfig"}),
            "node_modules/@x/tsconfig/base.json": json.dumps({"compilerOptions": {}}),
        },
    ),
    "linked assets": ({"include": ["src"]}, {"assets/logo.svg": "<svg/>\n"}),
}


def _extended_member(files: dict[str, str], member: str, shape: str) -> None:
    """`member`'s config in `shape` (`_EXTENDED_SHAPES`), with what it needs, into `files`."""
    config, beside = _EXTENDED_SHAPES[shape]
    files.update(beside)
    files[f"{member}/tsconfig.json"] = json.dumps(config)


@pytest.mark.parametrize("shape", sorted(_EXTENDED_SHAPES))
def test_an_extended_member_config_edit_rebuilds_that_member_beside_a_shared_errored_project(
    tmp_path: Path, shape: str
) -> None:
    """The root names `m1`, `m2` and `m3`; `m1` and `m2` reference `shared`, whose config
    names an option tsc 5.9.3 rejects (TS5025). `m3` lists `src`, extending a config beside
    the root or one of a package installed in node_modules, or with `src/assets` a link to
    a directory of no TypeScript file. The window edits m3's config: read at the base with
    the config it extends, and the link's target beside its paths, it lists `m3/src`, so it
    gives no project a file, and the pass rebuilds `m3` alone and exits 0, where rebuilding
    `shared` beside `m1` and `m2` would fail the pass on that shared project."""
    references = [{"path": "m1"}, {"path": "m2"}, {"path": "m3"}]
    shared = {"compilerOptions": {"strictt": True}, "include": ["."]}
    leaf = json.dumps({"include": ["."], "references": [{"path": "../shared"}]})
    files = {
        "tsconfig.json": json.dumps({"files": [], "references": references}),
        "m1/tsconfig.json": leaf,
        "m1/a.ts": "export const a = 1;\n",
        "m2/tsconfig.json": leaf,
        "m2/b.ts": "export const b = 1;\n",
        "shared/tsconfig.json": json.dumps(shared),
        "shared/s.ts": "export const s = 1;\n",
        "m3/src/c.ts": "export const c = 1;\n",
    }
    _extended_member(files, "m3", shape)
    repo, base = _layout(tmp_path, files)
    if shape == "linked assets":
        (repo / "m3/src/assets").symlink_to("../../assets")
        base = _commit(repo, "a link to the assets")
    m3 = {**_EXTENDED_SHAPES[shape][0], "compilerOptions": {}}
    (repo / "m3/tsconfig.json").write_text(json.dumps(m3))
    head = _commit(repo, "m3's config changes")
    proc = _compiled_status(tmp_path, repo, base, head)
    assert proc.returncode == 0, proc.stderr
    assert _targets(_runs((tmp_path / "calls").read_text())) == ["m3"]


@pytest.mark.parametrize("shape", ["relative extends", "package extends"])
def test_a_deleted_member_with_an_extended_config_rebuilds_no_errored_member(
    tmp_path: Path, shape: str
) -> None:
    """The root names `app` and `bad`, whose config names an option tsc 5.9.3 rejects
    (TS5025); `app` lists `src`, extending a config beside the root or one of a package
    installed in node_modules. The window deletes `app` and keeps the root's reference:
    app's config, read at the base with the config it extends, lists `app/src` alone, which
    no project lists at the head, so the pass rebuilds no member and exits 0."""
    references = [{"path": "app"}, {"path": "bad"}]
    bad = {"compilerOptions": {"strictt": True}, "include": ["."]}
    files = {
        "tsconfig.json": json.dumps({"files": [], "references": references}),
        "app/src/a.ts": "export const a = 1;\n",
        "bad/tsconfig.json": json.dumps(bad),
        "bad/b.ts": "export const b = 1;\n",
    }
    _extended_member(files, "app", shape)
    repo, base = _layout(tmp_path, files)
    _git(repo, "rm", "-rq", "app")
    head = _commit(repo, "app goes")
    proc = _compiled_status(tmp_path, repo, base, head)
    assert proc.returncode == 0, proc.stderr
    calls = tmp_path / "calls"
    assert _runs(calls.read_text() if calls.exists() else "") == []


@pytest.mark.parametrize("window", ["app deleted", "bad's own file edited"])
def test_a_member_whose_config_does_not_load_runs_only_for_its_own_change(
    tmp_path: Path, window: str
) -> None:
    """`bad`'s config names an option tsc 5.9.3 rejects (TS5025) and lists x.ts and b.ts;
    `app` lists x.ts too and owns it, as an error-free holder. The window deletes `app`,
    which leaves x.ts to `bad`: bad's run is known to fail, so the pass rebuilds no member
    for it and exits 0, x.ts keeping its rows, skipped, so marked stale. Or the window edits
    b.ts, which `bad` alone lists: `bad` is the one member rebuilt, and with every member
    failed the pass fails."""
    references = [{"path": "app"}, {"path": "bad"}]
    bad = {"compilerOptions": {"strictt": True}, "files": ["x.ts", "b.ts"]}
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": references}),
            "app/tsconfig.json": json.dumps({"files": ["a.ts", "../bad/x.ts"]}),
            "app/a.ts": "export const a = 1;\n",
            "bad/tsconfig.json": json.dumps(bad),
            "bad/x.ts": "export const x = 1;\n",
            "bad/b.ts": "export const b = 1;\n",
        },
    )
    if window == "app deleted":
        _git(repo, "rm", "-rq", "app")
    else:
        (repo / "bad/b.ts").write_text("export const b = 2;\n")
    head = _commit(repo, window)
    proc = _compiled_status(tmp_path, repo, base, head)
    calls = tmp_path / "calls"
    runs = _targets(_runs(calls.read_text() if calls.exists() else ""))
    if window == "app deleted":
        assert proc.returncode == 0, proc.stderr
        assert runs == []
        delta = json.loads((tmp_path / "delta.json").read_text())
        assert delta["deleted_files"] == ["app/a.ts"]
        assert delta["skipped_files"] == ["bad/x.ts"]
    else:
        assert proc.returncode == 1
        assert runs == ["bad"]
        assert "every member failed" in proc.stderr


def test_a_file_a_config_drops_takes_its_document_from_the_project_that_owns_it_now(
    tmp_path: Path,
) -> None:
    """`app` lists keep.ts, x.ts and red.ts, and `lib` lists blue.ts and `../app/x.ts`; each
    maps `@target` to its own color file, which x.ts imports. The window drops x.ts from
    app's `files`: tsc 5.9.3 then resolves the import to blue.ts under `lib`, which owns
    x.ts at the head, so the window rebuilds `lib` beside `app`, and the delta holds the
    document of x.ts that lib's run gives, where the merge would keep the rows `app`
    compiled against red.ts while `lib` did not run."""
    references = [{"path": "app"}, {"path": "lib"}]
    app = {"compilerOptions": {"paths": {"@target": ["./red.ts"]}}}
    lib = {"compilerOptions": {"paths": {"@target": ["./blue.ts"]}}}
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": references}),
            "app/tsconfig.json": json.dumps({**app, "files": ["keep.ts", "x.ts", "red.ts"]}),
            "app/keep.ts": "export const keep = 1;\n",
            "app/red.ts": 'export const color = "red";\n',
            "app/x.ts": 'import { color } from "@target";\nexport const x = color;\n',
            "lib/tsconfig.json": json.dumps({**lib, "files": ["blue.ts", "../app/x.ts"]}),
            "lib/blue.ts": 'export const color = "blue";\n',
        },
    )
    (repo / "app/tsconfig.json").write_text(json.dumps({**app, "files": ["keep.ts", "red.ts"]}))
    head = _commit(repo, "app stops listing x")
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert _targets(_runs((tmp_path / "calls").read_text())) == ["app", "lib"]
    assert sorted(f["path"] for f in delta["files"]) == [
        "app/keep.ts",
        "app/red.ts",
        "app/x.ts",
        "lib/blue.ts",
    ]
    assert delta["deleted_files"] == []


def test_a_moved_file_that_drops_a_covered_member_rebuilds_every_member(tmp_path: Path) -> None:
    """The root's include covers `packages/*/src`, so `a` and `b`, whose configs list `src`
    and `test`, are members (`_covered_umbrella`). The window moves a's one source to `lib`:
    `a` then shares no file with the root and is no member, which no config change names,
    so the window rebuilds every member and converts in full, and a's test file, which no
    build at the head compiles, is retired."""
    from server.code.app.index.compiler_tier import gone_documents
    from server.code.app.index.delta_file import open_delta

    files = {
        "tsconfig.json": json.dumps({"include": ["packages/*/src/**/*.ts"]}),
        "package.json": json.dumps({"name": "root", "private": True}),
    }
    for name in "ab":
        files[f"packages/{name}/tsconfig.json"] = json.dumps({"include": ["src", "test"]})
        files[f"packages/{name}/src/index.ts"] = f"export const {name} = 1;\n"
        files[f"packages/{name}/test/x.test.ts"] = "export const t = 1;\n"
    repo, base = _layout(tmp_path, files)
    (repo / "packages/a/lib").mkdir()
    _git(repo, "mv", "packages/a/src/index.ts", "packages/a/lib/index.ts")
    head = _commit(repo, "a's source moves to lib")
    delta = _compiled_delta(tmp_path, repo, base, head)
    live = {p for p in files if p.endswith(".ts")}
    gone = gone_documents(live, open_delta(tmp_path / "delta.json"), "typescript")
    assert "packages/a/test/x.test.ts" in gone
    assert "packages/b/test/x.test.ts" not in gone
    assert "packages/b/src/index.ts" in {f["path"] for f in delta["files"]}


def test_a_config_rebuild_retires_a_file_its_project_no_longer_compiles(tmp_path: Path) -> None:
    """The root project's `files` lists consumer.ts and keep.ts, and the window drops the
    unimported consumer.ts from it, leaving the file tracked: tsc 5.9.3 `--showConfig`
    then lists keep.ts alone. The window holds no deletion, and the pass rebuilt the
    whole workspace, so the delta lists consumer.ts as deleted itself, its rows
    describing a build that no longer compiles it, and is marked full, so the worker
    retires any other document the index does not emit too."""
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": ["consumer.ts", "keep.ts"]}),
            "consumer.ts": 'import { k } from "./keep";\nexport function consume() { k(); }\n',
            "keep.ts": "export function k() {}\n",
        },
    )
    (repo / "tsconfig.json").write_text(json.dumps({"files": ["keep.ts"]}))
    head = _commit(repo, "drop the consumer from the project")
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert [f["path"] for f in delta["files"]] == ["keep.ts"]
    assert delta["deleted_files"] == ["consumer.ts"]
    assert delta["skipped_files"] == []
    assert "--full" in _convert_args(_run(tmp_path, repo, base, head))


@pytest.mark.parametrize("mode", ["worker", "upload"])
@pytest.mark.parametrize("member", [False, True], ids=["root project", "member"])
@pytest.mark.parametrize("edited", [True, False], ids=["view.tsx edited", "view.tsx unchanged"])
def test_a_window_retires_a_changed_file_its_project_no_longer_compiles(
    tmp_path: Path, member: bool, mode: str, edited: bool
) -> None:
    """The project's `include` reads `src`, which holds view.tsx and util.ts. The window
    adds view.ts beside view.tsx, editing view.tsx or not, with no config changed: tsc
    5.9.3 `--showConfig` then lists view.ts and util.ts, since a wildcard keeps one file of
    a name, the first of its extension's group. The index holds no document for view.tsx,
    and the delta lists it as deleted: its rows describe bytes no build compiles. An
    added file's same-name siblings are in the window for that, as a deleted file's are.
    tool.ts, outside the `include` and unchanged, is in no index either and keeps what it
    holds: the window lists only its own files. The next window deletes view.ts alone,
    and tsc lists view.tsx again: the delta holds its document beside the deletion, as a
    full run does, in an upload as in the worker's delta."""
    prefix = "packages/app/" if member else ""
    files = {
        f"{prefix}tsconfig.json": json.dumps({"include": ["src"]}),
        f"{prefix}src/view.tsx": "export const v = 1;\n",
        f"{prefix}src/util.ts": "export const u = 1;\n",
        f"{prefix}scripts/tool.ts": "export const t = 1;\n",
    }
    if member:
        files["tsconfig.json"] = json.dumps({"files": [], "references": [{"path": "packages/app"}]})
    repo, base = _layout(tmp_path, files)

    def window(base: str, head: str) -> dict[str, Any]:
        if mode == "worker":
            return _compiled_delta(tmp_path, repo, base, head)
        proc = _uploaded_status(tmp_path, repo, base)
        assert proc.returncode == 0, proc.stderr
        return json.loads((tmp_path / "uploaded.json").read_text())

    if edited:
        (repo / f"{prefix}src/view.tsx").write_text("export const v = 2;\n")
    (repo / f"{prefix}src/view.ts").write_text("export const v = 3;\n")
    head = _commit(repo, "a view.ts beside view.tsx")
    delta = window(base, head)
    assert [f["path"] for f in delta["files"]] == [f"{prefix}src/view.ts"]
    assert delta["deleted_files"] == [f"{prefix}src/view.tsx"]
    assert delta["skipped_files"] == []
    (repo / f"{prefix}src/view.ts").unlink()
    after = _commit(repo, "view.tsx alone again")
    delta = window(head, after)
    assert [f["path"] for f in delta["files"]] == [f"{prefix}src/view.tsx"]
    assert delta["deleted_files"] == [f"{prefix}src/view.ts"]
    assert delta["skipped_files"] == []
    full = _compiled_delta(tmp_path, repo, "--full", after)
    assert f"{prefix}src/view.tsx" in [f["path"] for f in full["files"]]


@pytest.mark.parametrize("mode", ["worker", "upload"])
@pytest.mark.parametrize("listing", ["include", "reference"])
def test_a_deletion_outside_every_member_gives_its_namesake_back_to_the_member_listing_it(
    tmp_path: Path, mode: str, listing: str
) -> None:
    """The root names `app`, whose `include` reads `../shared`, or which references the
    project there, and `shared` holds view.ts and view.tsx: tsc 5.9.3 `--listFiles` lists
    view.ts alone. The window deletes view.ts, and tsc lists view.tsx: no member's
    directory holds either file, and the window rebuilds `app`, whose run emits view.tsx at
    the head, so the delta holds its document beside the deletion, as a full run does. The
    next window adds view.ts back, which takes view.tsx out of the list again, and the
    delta lists view.tsx as deleted, in an upload as in the worker's delta."""
    files = {
        "tsconfig.json": json.dumps({"files": [], "references": [{"path": "app"}]}),
        "app/tsconfig.json": json.dumps({"include": ["../shared"]}),
        "shared/view.ts": "export const v = 1;\n",
        "shared/view.tsx": "export const v = 2;\n",
    }
    if listing == "reference":
        app = {"include": ["."], "references": [{"path": "../shared"}]}
        files["app/tsconfig.json"] = json.dumps(app)
        files["app/a.ts"] = "export const a = 1;\n"
        files["shared/tsconfig.json"] = json.dumps({"include": ["."]})
    repo, base = _layout(tmp_path, files)

    def window(base: str, head: str) -> dict[str, Any]:
        if mode == "worker":
            return _compiled_delta(tmp_path, repo, base, head)
        proc = _uploaded_status(tmp_path, repo, base)
        assert proc.returncode == 0, proc.stderr
        return json.loads((tmp_path / "uploaded.json").read_text())

    (repo / "shared/view.ts").unlink()
    head = _commit(repo, "view.tsx alone")
    delta = window(base, head)
    assert [f["path"] for f in delta["files"]] == ["shared/view.tsx"]
    assert delta["deleted_files"] == ["shared/view.ts"]
    assert delta["skipped_files"] == []
    (repo / "shared/view.ts").write_text("export const v = 3;\n")
    after = _commit(repo, "view.ts back beside view.tsx")
    delta = window(head, after)
    assert [f["path"] for f in delta["files"]] == ["shared/view.ts"]
    assert delta["deleted_files"] == ["shared/view.tsx"]
    assert delta["skipped_files"] == []


@pytest.mark.parametrize("mode", ["worker", "upload"])
def test_a_tsx_file_named_like_a_declaration_shares_its_name_with_the_declaration(
    tmp_path: Path, mode: str
) -> None:
    """`src` holds util.ts and view.d.d.ts, and the window adds view.d.tsx: both are named
    `view.d`, and tsc 5.9.3 `--showConfig` then lists util.ts and view.d.tsx, so the delta
    lists view.d.d.ts as deleted. The next window deletes view.d.tsx, tsc lists
    view.d.d.ts again, and the delta holds its document, in an upload as in the worker's
    delta."""
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"include": ["src"]}),
            "src/util.ts": "export const u = 1;\n",
            "src/view.d.d.ts": "export declare const v: number;\n",
        },
    )

    def window(base: str, head: str) -> dict[str, Any]:
        if mode == "worker":
            return _compiled_delta(tmp_path, repo, base, head)
        proc = _uploaded_status(tmp_path, repo, base)
        assert proc.returncode == 0, proc.stderr
        return json.loads((tmp_path / "uploaded.json").read_text())

    (repo / "src/view.d.tsx").write_text("export const v = 1;\n")
    head = _commit(repo, "a view.d.tsx beside view.d.d.ts")
    delta = window(base, head)
    assert [f["path"] for f in delta["files"]] == ["src/view.d.tsx"]
    assert delta["deleted_files"] == ["src/view.d.d.ts"]
    (repo / "src/view.d.tsx").unlink()
    after = _commit(repo, "view.d.d.ts alone again")
    delta = window(head, after)
    assert [f["path"] for f in delta["files"]] == ["src/view.d.d.ts"]
    assert delta["deleted_files"] == ["src/view.d.tsx"]


def _umbrella_with_a_nested_member(tmp_path: Path) -> tuple[Path, str]:
    """`app` compiles `consumer.ts`, `keep.ts` and the nested member `worker`'s `w.ts`,
    whose document the merge takes from `worker` alone; `lib` stands beside them."""
    return _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {
                    "files": [],
                    "references": [
                        {"path": "packages/app"},
                        {"path": "packages/app/worker"},
                        {"path": "packages/lib"},
                    ],
                }
            ),
            "packages/app/tsconfig.json": json.dumps(
                {"files": ["src/consumer.ts", "src/keep.ts", "worker/w.ts"]}
            ),
            "packages/app/src/consumer.ts": "export function consume() {}\n",
            "packages/app/src/keep.ts": "export function k() {}\n",
            "packages/app/worker/tsconfig.json": json.dumps({"include": ["."]}),
            "packages/app/worker/w.ts": "export function w() {}\n",
            "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
            "packages/lib/src/b.ts": "export function b() {}\n",
        },
    )


_STRICTT = {"compilerOptions": {"strictt": True}}


def _assert_kept(tmp_path: Path, delta: dict[str, Any], kept: list[str], live: set[str]) -> None:
    """`kept` are skipped, in no `deleted_files`, and, after a full pass, which the worker
    applies by retiring each live document the delta neither holds nor skips, retired by
    none of `gone_documents` either."""
    from server.code.app.index.compiler_tier import gone_documents
    from server.code.app.index.delta_file import open_delta

    assert set(kept) <= set(delta["skipped_files"])
    assert not set(kept) & set(delta["deleted_files"])
    gone = gone_documents(live, open_delta(tmp_path / "delta.json"), "typescript")
    assert not set(kept) & set(gone)


@pytest.mark.parametrize("shape", ["covered member", "root member"])
@pytest.mark.parametrize("window", ["a file edited", "the option added", "full"])
def test_a_members_own_run_whose_config_does_not_load_fails_the_pass(
    tmp_path: Path, shape: str, window: str
) -> None:
    """A member whose directory holds another member's runs its own files alone, through a
    generated config, a run no other member reads: `app` above `worker`
    (`_umbrella_with_a_nested_member`), or the root's own files beside `packages/a`. Its
    config names an option tsc 5.9.3 rejects (TS5025) at both ends of a window that edits
    one of its files, from the head of one that adds the option, or on a full pass: its
    run fails, a run no one member's merge owns, and the pass fails, keeping each of its
    files' rows."""
    if shape == "covered member":
        repo, base = _umbrella_with_a_nested_member(tmp_path)
        config, edited = repo / "packages/app/tsconfig.json", repo / "packages/app/src/keep.ts"
    else:
        root = {"include": ["src", "packages"], "references": [{"path": "packages/a"}]}
        repo, base = _layout(
            tmp_path,
            {
                "tsconfig.json": json.dumps(root),
                "src/root.ts": "export const r = 1;\n",
                "packages/a/tsconfig.json": json.dumps({"include": ["."]}),
                "packages/a/a.ts": "export const a = 1;\n",
            },
        )
        config, edited = repo / "tsconfig.json", repo / "src/root.ts"
    strict = {**json.loads(config.read_text()), **_STRICTT}
    if window != "the option added":
        config.write_text(json.dumps(strict))
        base = _commit(repo, "the config names an option tsc rejects")
    if window == "a file edited":
        edited.write_text("export const edited = 1;\n")
    elif window == "the option added":
        config.write_text(json.dumps(strict))
    head = _commit(repo, window) if window != "full" else base
    proc = _compiled_status(tmp_path, repo, "--full" if window == "full" else base, head)
    assert proc.returncode == 1
    assert "scip-typescript failed on" in proc.stderr
    assert not (tmp_path / "delta.json").exists()


def test_a_member_named_by_its_tsconfig_keeps_its_files_outside_its_directory(
    tmp_path: Path,
) -> None:
    """The root references `packages/f/tsconfig.json`, which lists f.ts and
    `../../shared/s.ts`, and `packages/g`. A full pass: f's indexer fails, g's runs. The
    ownership map names f's project `packages/f`, as the merge names the member, so
    shared/s.ts, outside f's directory, is skipped, kept and marked stale, not retired."""
    references = [{"path": "packages/f/tsconfig.json"}, {"path": "packages/g"}]
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": references}),
            "packages/f/tsconfig.json": json.dumps({"files": ["f.ts", "../../shared/s.ts"]}),
            "packages/f/f.ts": "export const f = 1;\n",
            "shared/s.ts": "export const s = 1;\n",
            "packages/g/tsconfig.json": json.dumps({"include": ["."]}),
            "packages/g/g.ts": "export const g = 1;\n",
        },
    )
    delta = _compiled_delta(tmp_path, repo, "--full", base, {"BROKEN_PROJECT": "packages/f"})
    assert [f["path"] for f in delta["files"]] == ["packages/g/g.ts"]
    kept = ["packages/f/f.ts", "shared/s.ts"]
    _assert_kept(tmp_path, delta, kept, {*kept, "packages/g/g.ts"})


def test_a_member_rebuild_retires_only_the_files_no_member_left_out_compiles(
    tmp_path: Path,
) -> None:
    """`app`'s tsconfig drops consumer.ts and the nested member's w.ts. The window
    rebuilds `app` alone: consumer.ts, which only `app` can give the merge, is retired.
    w.ts is `worker`'s, which did not run, and b.ts is `lib`'s: their rows stay."""
    repo, base = _umbrella_with_a_nested_member(tmp_path)
    (repo / "packages/app/tsconfig.json").write_text(json.dumps({"files": ["src/keep.ts"]}))
    head = _commit(repo, "app drops two files")
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert [f["path"] for f in delta["files"]] == ["packages/app/src/keep.ts"]
    assert delta["deleted_files"] == ["packages/app/src/consumer.ts"]


def test_a_rebuild_keeps_a_failed_members_files_and_retires_another_members(
    tmp_path: Path,
) -> None:
    """A root manifest rebuilds every member, and `lib`'s indexer fails: its file is
    skipped, so its rows stay, marked stale. `app` drops consumer.ts in the same window,
    and consumer.ts is retired."""
    repo, base = _umbrella_with_a_nested_member(tmp_path)
    (repo / "package.json").write_text('{"name": "root"}\n')
    (repo / "packages/app/tsconfig.json").write_text(
        json.dumps({"files": ["src/keep.ts", "worker/w.ts"]})
    )
    head = _commit(repo, "a manifest, and app drops the consumer")
    delta = _compiled_delta(tmp_path, repo, base, head, {"BROKEN_PROJECT": "packages/lib"})
    assert [f["path"] for f in delta["files"]] == [
        "packages/app/src/keep.ts",
        "packages/app/worker/w.ts",
    ]
    assert delta["skipped_files"] == ["packages/lib/src/b.ts"]
    assert delta["deleted_files"] == ["packages/app/src/consumer.ts"]


def test_a_member_the_umbrella_drops_has_its_files_retired(tmp_path: Path) -> None:
    """The root tsconfig stops naming `lib`, so the window rebuilds every member left. No
    member owns b.ts now and no member's index can hold it: its rows describe a build the
    umbrella no longer runs, and the delta retires them."""
    repo, base = _umbrella_with_a_nested_member(tmp_path)
    (repo / "tsconfig.json").write_text(
        json.dumps(
            {"files": [], "references": [{"path": "packages/app"}, {"path": "packages/app/worker"}]}
        )
    )
    head = _commit(repo, "the umbrella drops lib")
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert [f["path"] for f in delta["files"]] == [
        "packages/app/src/consumer.ts",
        "packages/app/src/keep.ts",
        "packages/app/worker/w.ts",
    ]
    assert delta["deleted_files"] == ["packages/lib/src/b.ts"]


@pytest.mark.parametrize("edited", ["app/tsconfig.json", "config/base.json"])
def test_a_file_a_reference_names_with_backslashes_outside_it_keeps_its_document(
    tmp_path: Path, edited: str
) -> None:
    """The root names `app` and `lib`. `app` lists main.ts and references `../config`,
    which extends `./base.json`, whose `files` lists `../app/consumer.ts`, both written
    with backslashes: tsc 5.9.3 `--showConfig` reads a backslash as a `/` and lists
    consumer.ts under `config`. Its project runs for `app`, and a window that only turns
    on `strict` in `app`'s config or in the base keeps consumer.ts in the merged index
    and retires nothing."""
    configs = {
        "app/tsconfig.json": {"files": ["main.ts"], "references": [{"path": "../config"}]},
        "config/base.json": {"files": ["..\\app\\consumer.ts"]},
    }
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "app"}, {"path": "lib"}]}
            ),
            **{rel: json.dumps(config) for rel, config in configs.items()},
            "config/tsconfig.json": json.dumps({"extends": ".\\base.json"}),
            "app/main.ts": "export const m = 1;\n",
            "app/consumer.ts": "export const c = 1;\n",
            "lib/tsconfig.json": json.dumps({"include": ["src"]}),
            "lib/src/b.ts": "export const b = 1;\n",
        },
    )
    (repo / edited).write_text(json.dumps({"compilerOptions": {"strict": True}, **configs[edited]}))
    head = _commit(repo, "strict")
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert delta["deleted_files"] == []
    assert "app/consumer.ts" in [f["path"] for f in delta["files"]]


@pytest.mark.parametrize("mode", ["worker", "upload"])
def test_a_reference_written_with_backslashes_keeps_the_documents_of_its_project(
    tmp_path: Path, mode: str
) -> None:
    """The root names `app` and `lib`. `app` lists main.ts and references `../config`,
    written with a backslash, whose project lists consumer.ts in `app`: tsc 5.9.3
    `-b --dry --verbose` reads the backslash as a `/` and builds `config`. A window that
    edits consumer.ts runs `config` for `app`, and the merged index keeps consumer.ts, in
    an upload as in the worker's delta."""
    app = {"files": ["main.ts"], "references": [{"path": "..\\config"}]}
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "app"}, {"path": "lib"}]}
            ),
            "app/tsconfig.json": json.dumps(app),
            "app/main.ts": "export const m = 1;\n",
            "app/consumer.ts": "export const c = 1;\n",
            "config/tsconfig.json": json.dumps({"files": ["../app/consumer.ts"]}),
            "lib/tsconfig.json": json.dumps({"include": ["src"]}),
            "lib/src/b.ts": "export const b = 1;\n",
        },
    )
    (repo / "app/consumer.ts").write_text("export const c = 2;\n")
    head = _commit(repo, "edit consumer.ts")
    if mode == "worker":
        delta = _compiled_delta(tmp_path, repo, base, head)
    else:
        proc = _uploaded_status(tmp_path, repo, base)
        assert proc.returncode == 0, proc.stderr
        delta = json.loads((tmp_path / "uploaded.json").read_text())
    assert delta["deleted_files"] == []
    assert [f["path"] for f in delta["files"]] == ["app/consumer.ts"]


# Upload mode's reads of the server, stubbed: the identity query answers `FAKE_IDENT`, and
# the upload is the real converter's --dry-run into `UPLOADED`, the delta the server's
# apply would read. Every other helper runs for real.
_UPLOAD_PYTHON = """#!/usr/bin/env bash
case "${1-}" in
  -)
    cat >/dev/null
    echo "$FAKE_IDENT"
    exit 0
    ;;
  *scip_to_delta.py)
    args=()
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --loom-url | --token | --org | --namespace) shift 2 ;;
        *)
          args+=("$1")
          shift
          ;;
      esac
    done
    exec "$REAL_PYTHON" "${args[@]}" --dry-run "$UPLOADED"
    ;;
esac
exec "$REAL_PYTHON" "$@"
"""


def _uploaded_status(
    tmp_path: Path, repo: Path, watermark: str
) -> subprocess.CompletedProcess[str]:
    """An upload-mode pass over `repo`'s checked-out head, the tier's watermark at
    `watermark`, with an index of each project's root files (`_FILES_WRITER`); the delta
    it sends is written to `uploaded.json`."""
    import shutil

    bin_dir = tmp_path / "upload-bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("scip-typescript", _FAKE_SCIP_INDEXING), ("python", _UPLOAD_PYTHON)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    writer = tmp_path / "files_writer.py"
    writer.write_text(_FILES_WRITER)
    env = {
        **os.environ,
        "CALLS": str(tmp_path / "calls"),
        "FAKE_IDENT": f"org ns {watermark}",
        "LOOM_API_KEY": "k",
        "PYTHON": str(bin_dir / "python"),
        "REAL_PYTHON": shutil.which("python3") or "python3",
        "SCIP_TYPESCRIPT": str(bin_dir / "scip-typescript"),
        "SCIP_VENDOR": str(_SCRIPT.parent / "vendor"),
        "SCIP_WRITER": str(writer),
        "UPLOADED": str(tmp_path / "uploaded.json"),
    }
    for name in ("DELTA_OUT", "SCIP_TS_PROJECTS", "SCIP_STOP_ON_FAILED_DOCUMENT", "SCIP_TS_PATHS"):
        env.pop(name, None)
    return subprocess.run(
        ["bash", str(_SCRIPT), str(repo), "http://loom", "org", "ns"],
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("beside", "base_edited"),
    [(False, False), (True, True), (True, False)],
    ids=["last member", "beside a member", "beside a member, base kept"],
)
@pytest.mark.parametrize("mode", ["worker", "upload"])
def test_a_rebuild_that_skips_the_last_member_still_speaks_for_the_tier(
    tmp_path: Path, mode: str, beside: bool, base_edited: bool
) -> None:
    """The root references `app/build.json`, and the window deletes that config and keeps
    `app/src/a.ts`. The rebuild skips the member it finds missing, which compiles nothing:
    its index holds no document of `app`. When `app` is the last member, or the window
    also edits `tsconfig.base.json`, which it and `lib` extend, the rebuild takes every
    member, `lib` runs beside it, and the delta is marked full. When the window leaves
    that config as it is, the rebuild takes `app` alone and indexes nothing. Either way
    the delta lists a.ts, which only `app` owns and no build at the head compiles, as
    deleted, so an upload, whose apply reads no live paths, retires its rows as the
    worker does."""
    members = [{"path": "app/build.json"}, *([{"path": "lib"}] if beside else [])]
    files = {
        "tsconfig.json": json.dumps({"files": [], "references": members}),
        "app/build.json": json.dumps({"include": ["src"]}),
        "app/src/a.ts": "export const a = 1;\n",
    }
    if beside:
        files |= {
            "tsconfig.base.json": json.dumps({"compilerOptions": {"strict": True}}),
            "app/build.json": json.dumps({"extends": "../tsconfig.base.json", "include": ["src"]}),
            "lib/tsconfig.json": json.dumps(
                {"extends": "../tsconfig.base.json", "include": ["src"]}
            ),
            "lib/src/b.ts": "export const b = 1;\n",
        }
    repo, base = _layout(tmp_path, files)
    (repo / "app/build.json").unlink()
    if base_edited:
        (repo / "tsconfig.base.json").write_text(json.dumps({"compilerOptions": {}}))
    head = _commit(repo, "delete a member's config")
    if mode == "worker":
        proc, out = _compiled_status(tmp_path, repo, base, head), tmp_path / "delta.json"
    else:
        proc, out = _uploaded_status(tmp_path, repo, base), tmp_path / "uploaded.json"
    assert proc.returncode == 0, proc.stderr
    assert "project app/build.json is not in the tree — skipped" in proc.stderr
    delta = json.loads(out.read_text())
    assert delta["commit"] == head and delta["base"] == base
    every = base_edited or not beside
    assert [f["path"] for f in delta["files"]] == (["lib/src/b.ts"] if base_edited else [])
    assert delta["deleted_files"] == ["app/src/a.ts"]
    assert delta["skipped_files"] == []
    assert delta.get("features", []) == (["full"] if every else [])


@pytest.mark.parametrize("mode", ["worker", "upload"])
def test_a_window_that_selects_only_a_member_with_no_config_retires_its_changed_file(
    tmp_path: Path, mode: str
) -> None:
    """The root references `app/build.json`, which neither the base nor the head holds,
    and `lib`, and the window edits `app/src/a.ts` alone. The rebuild selects `app`, which
    owns the file by its directory, skips it and indexes nothing: no build compiles a.ts,
    and the delta lists it as deleted, of the window's files alone, while `lib`'s file,
    which the window did not change, keeps its rows."""
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "app/build.json"}, {"path": "lib"}]}
        ),
        "app/src/a.ts": "export const a = 1;\n",
        "lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "lib/src/c.ts": "export const c = 1;\n",
    }
    repo, base = _layout(tmp_path, files)
    (repo / "app/src/a.ts").write_text("export const a = 2;\n")
    head = _commit(repo, "edit a file of a member with no config")
    if mode == "worker":
        proc, out = _compiled_status(tmp_path, repo, base, head), tmp_path / "delta.json"
    else:
        proc, out = _uploaded_status(tmp_path, repo, base), tmp_path / "uploaded.json"
    assert proc.returncode == 0, proc.stderr
    assert "project app/build.json is not in the tree — skipped" in proc.stderr
    delta = json.loads(out.read_text())
    assert delta["files"] == []
    assert delta["deleted_files"] == ["app/src/a.ts"]
    assert delta["skipped_files"] == []
    assert "full" not in delta.get("features", [])


@pytest.mark.parametrize("name", ["tsconfig.build.json", "build.json"])
@pytest.mark.parametrize("mode", ["worker", "upload"])
def test_a_file_a_deleted_nested_config_named_keeps_its_document_from_the_member_above(
    tmp_path: Path, mode: str, name: str
) -> None:
    """The root references `app`, whose tsconfig lists keep.ts and worker/w.ts,
    `app/worker/tsconfig.build.json`, which lists w.ts, and `lib`. The window deletes the
    nested config alone: tsc 5.9.3 `--showConfig` still lists both files for `app`. The
    rebuild takes `app` and skips the nested member, which is not in the tree and owns
    nothing then, so the merge keeps w.ts's document from `app`, and the delta lists no
    file as deleted, in an upload as in the worker's delta. A nested config named
    `build.json`, no tsconfig's name, selects `app` the same way: its member is gone, and
    `app`, whose directory holds it, owns w.ts then and rebuilds it."""
    nested = f"app/worker/{name}"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [{"path": "app"}, {"path": nested}, {"path": "lib"}],
            }
        ),
        "app/tsconfig.json": json.dumps({"files": ["keep.ts", "worker/w.ts"]}),
        "app/keep.ts": "export function k() {}\n",
        nested: json.dumps({"files": ["w.ts"]}),
        "app/worker/w.ts": "export function w() {}\n",
        "lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "lib/src/b.ts": "export const b = 1;\n",
    }
    repo, base = _layout(tmp_path, files)
    (repo / nested).unlink()
    head = _commit(repo, "delete the nested config")
    if mode == "worker":
        proc, out = _compiled_status(tmp_path, repo, base, head), tmp_path / "delta.json"
    else:
        proc, out = _uploaded_status(tmp_path, repo, base), tmp_path / "uploaded.json"
    assert proc.returncode == 0, proc.stderr
    assert f"project {nested} is not in the tree — skipped" in proc.stderr
    delta = json.loads(out.read_text())
    assert [f["path"] for f in delta["files"]] == ["app/keep.ts", "app/worker/w.ts"]
    assert delta["deleted_files"] == []
    assert delta["skipped_files"] == []
    assert "full" not in delta.get("features", [])


@pytest.mark.parametrize("deleted", [False, True], ids=["edited", "deleted"])
@pytest.mark.parametrize("mode", ["worker", "upload"])
def test_a_member_config_change_rebuilds_the_configs_that_share_its_directory(
    tmp_path: Path, mode: str, deleted: bool
) -> None:
    """The root references `app/build.json`, which lists consumer.ts and keep.ts,
    `app/test.json`, which lists test.ts, and `lib`. The window drops consumer.ts from
    `app/build.json` alone and keeps the file. Both configs of `app` own its files by
    their directory, so the rebuild takes the sibling too, though its config did not
    change, and `lib` stays out: the merged index holds no document of consumer.ts from
    either, and the delta lists it as deleted, where a sibling that did not run would
    have kept its rows as its own. When the window deletes `app/build.json` instead, the
    rebuild counts it as a member that ran and compiled nothing, so keep.ts goes too."""
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "app/build.json"},
                    {"path": "app/test.json"},
                    {"path": "lib"},
                ],
            }
        ),
        "app/build.json": json.dumps({"files": ["consumer.ts", "keep.ts"]}),
        "app/test.json": json.dumps({"files": ["test.ts"]}),
        "app/consumer.ts": 'import { k } from "./keep";\nexport function consume() { k(); }\n',
        "app/keep.ts": "export function k() {}\n",
        "app/test.ts": "export const t = 1;\n",
        "lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "lib/src/b.ts": "export const b = 1;\n",
    }
    repo, base = _layout(tmp_path, files)
    if deleted:
        (repo / "app/build.json").unlink()
    else:
        (repo / "app/build.json").write_text(json.dumps({"files": ["keep.ts"]}))
    head = _commit(repo, "drop the consumer from the build config")
    if mode == "worker":
        proc, out = _compiled_status(tmp_path, repo, base, head), tmp_path / "delta.json"
    else:
        proc, out = _uploaded_status(tmp_path, repo, base), tmp_path / "uploaded.json"
    assert proc.returncode == 0, proc.stderr
    delta = json.loads(out.read_text())
    gone = ["app/consumer.ts", "app/keep.ts"] if deleted else ["app/consumer.ts"]
    assert [f["path"] for f in delta["files"]] == sorted({"app/keep.ts", "app/test.ts"} - {*gone})
    assert delta["deleted_files"] == gone
    assert delta["skipped_files"] == []
    assert "full" not in delta.get("features", [])


@pytest.mark.parametrize("extends", [True, False], ids=["extended", "read-by-none"])
def test_an_alias_moved_in_the_root_jsconfig_reindexes_the_members_that_read_it(
    tmp_path: Path, extends: bool
) -> None:
    """The umbrella's root jsconfig.json moves its `paths` alias. When `app` extends it,
    as tsc 5.9.3 `--showConfig` shows `app` reading the alias, every member is indexed
    and converted whole, as for a shared root tsconfig. When no config reads it, tsc
    shows no member holding the alias, and the window, with no TypeScript change, writes
    no delta."""
    repo = _repo(tmp_path)
    alias = {"compilerOptions": {"baseUrl": ".", "paths": {"@x": ["shared/one.ts"]}}}
    app = {"include": ["src"], **({"extends": "../../jsconfig.json"} if extends else {})}
    for rel, text in {
        "jsconfig.json": json.dumps(alias),
        "shared/one.ts": "export function f() {}\n",
        "shared/two.ts": "export function f() {}\n",
        "packages/app/tsconfig.json": json.dumps(app),
        "packages/app/src/a.ts": 'import { f } from "@x";\nf();\n',
    }.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    base = _commit(repo, "alias to one")
    alias["compilerOptions"]["paths"] = {"@x": ["shared/two.ts"]}
    (repo / "jsconfig.json").write_text(json.dumps(alias))
    head = _commit(repo, "alias to two")
    log = _run(tmp_path, repo, base, head)
    if not extends:
        assert _runs(log) == []
        assert not (tmp_path / "delta.json").exists()
        return
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    convert_args = _convert_args(log)
    assert "--changed-files" not in convert_args
    assert convert_args[convert_args.index("--base") + 1] == base


def test_a_member_a_nested_hub_drops_has_its_files_retired(tmp_path: Path) -> None:
    """The root names the hub `packages/group` (`files: []`), which names `a` and `b`, and
    the window drops `b` from the hub alone: tsc 5.9.3 `-b --dry --verbose` then lists no
    `b` in the build. No member owns the hub's tsconfig, so only reading a change to a
    config the member list comes from as shared rebuilds the members, and the rebuild
    retires b's file, which no member owns now."""
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "packages/group"}, {"path": "packages/lib"}]}
            ),
            "packages/group/tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "a"}, {"path": "b"}]}
            ),
            "packages/group/a/tsconfig.json": json.dumps({"include": ["."]}),
            "packages/group/a/a.ts": "export function a() {}\n",
            "packages/group/b/tsconfig.json": json.dumps({"include": ["."]}),
            "packages/group/b/x.ts": 'import { a } from "../a/a";\nexport function x() { a(); }\n',
            "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
            "packages/lib/src/b.ts": "export function b() {}\n",
        },
    )
    (repo / "packages/group/tsconfig.json").write_text(
        json.dumps({"files": [], "references": [{"path": "a"}]})
    )
    head = _commit(repo, "the hub drops b")
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert [f["path"] for f in delta["files"]] == [
        "packages/group/a/a.ts",
        "packages/lib/src/b.ts",
    ]
    assert delta["deleted_files"] == ["packages/group/b/x.ts"]


def test_a_member_a_retargeted_hub_link_drops_has_its_files_retired(tmp_path: Path) -> None:
    """The root names the hub `hubs`, whose tracked tsconfig.json is a link to `one.json`,
    which names `../a`, and the window retargets the link to `two.json`, which names
    `../b`: git reports a change of the link alone, and the members go from `a` to `b`.
    The change rebuilds every member, and the rebuild retires a's file, which no member
    owns now."""
    repo, _ = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "hubs"}, {"path": "lib"}]}
            ),
            "hubs/one.json": json.dumps({"files": [], "references": [{"path": "../a"}]}),
            "hubs/two.json": json.dumps({"files": [], "references": [{"path": "../b"}]}),
            "a/tsconfig.json": json.dumps({"include": ["."]}),
            "a/a.ts": "export function a() {}\n",
            "b/tsconfig.json": json.dumps({"include": ["."]}),
            "b/x.ts": "export function x() {}\n",
            "lib/tsconfig.json": json.dumps({"include": ["src"]}),
            "lib/src/l.ts": "export function l() {}\n",
        },
    )
    link = repo / "hubs/tsconfig.json"
    link.symlink_to("one.json")
    base = _commit(repo, "the hub names a")
    link.unlink()
    link.symlink_to("two.json")
    head = _commit(repo, "the hub link names b")
    assert _git(repo, "diff", "--name-only", base, head) == "hubs/tsconfig.json"
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert [f["path"] for f in delta["files"]] == ["b/x.ts", "lib/src/l.ts"]
    assert delta["deleted_files"] == ["a/a.ts"]


def test_a_discovery_that_fails_fails_the_pass(tmp_path: Path) -> None:
    """Five links back to the hub's own directory name it again at each depth, past the
    configs the tree reads beyond the tracked tsconfig files (`MAX_REACHED_CONFIGS`): the
    pass fails before any indexer runs, where a discovery that printed nothing would index
    the umbrella root as one workspace."""
    links = [f"s{i}" for i in range(5)]
    references = [*({"path": link} for link in links), {"path": "../a"}]
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"files": [], "references": [{"path": "hubs"}]}),
            "hubs/tsconfig.json": json.dumps({"files": [], "references": references}),
            "a/tsconfig.json": json.dumps({"include": ["."]}),
            "a/a.ts": "export function a() {}\n",
        },
    )
    for link in links:
        (repo / "hubs" / link).symlink_to(".")
    head = _commit(repo, "five links back to the hub")
    proc, log = _run_status(tmp_path, repo, "--full", head)
    assert proc.returncode != 0, proc.stderr
    assert "more than 10000 configs" in proc.stderr
    assert _runs(log) == []
    assert not (tmp_path / "delta.json").exists()


@pytest.mark.parametrize("shape", ["file", "link", "large"])
def test_a_hub_that_turns_into_a_member_rebuilds_the_member_that_owns_its_members_files(
    tmp_path: Path, shape: str
) -> None:
    """The root names `pkg`, which compiles root.ts, and the hub `hubs`, which names
    `../pkg/a`, which compiles x.ts. The window turns hubs/tsconfig.json into a project
    that compiles own.ts, by an edit or by retargeting it as a link: `pkg/a` is no member
    then, and `pkg` owns x.ts but does not compile it. The config was a hub at the base,
    or, with 24,000 `paths` entries, one too large for the base's configs to be read from
    (`_BASE_CONFIG_LIMIT`), so the change rebuilds every member, and x.ts is retired."""
    shaped: dict[str, Any] = {"files": [], "references": [{"path": "../pkg/a"}]}
    if shape == "large":
        paths = {f"@gen/package-{i:05d}/*": [f"../gen/package-{i:05d}/*"] for i in range(24_000)}
        shaped["compilerOptions"] = {"paths": paths}
    hub = json.dumps(shaped)
    assert (len(hub) > 1 << 20) == (shape == "large")
    project = json.dumps({"files": ["own.ts"]})
    linked = shape == "link"
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "pkg"}, {"path": "hubs"}]}
            ),
            "pkg/tsconfig.json": json.dumps({"files": ["root.ts"]}),
            "pkg/root.ts": "export function r() {}\n",
            "pkg/a/tsconfig.json": json.dumps({"files": ["x.ts"]}),
            "pkg/a/x.ts": "export function x() {}\n",
            "hubs/own.ts": "export function o() {}\n",
            **({"hubs/hub.json": hub, "hubs/project.json": project} if linked else {}),
            **({} if linked else {"hubs/tsconfig.json": hub}),
        },
    )
    config = repo / "hubs/tsconfig.json"
    if linked:
        config.symlink_to("hub.json")
        base = _commit(repo, "the hub link names a hub")
        config.unlink()
        config.symlink_to("project.json")
    else:
        config.write_text(project)
    head = _commit(repo, "the hub turns into a project")
    assert _git(repo, "diff", "--name-only", base, head) == "hubs/tsconfig.json"
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert [f["path"] for f in delta["files"]] == ["hubs/own.ts", "pkg/root.ts"]
    assert delta["deleted_files"] == ["pkg/a/x.ts"]


def test_a_member_that_turns_into_a_hub_has_its_own_files_retired(tmp_path: Path) -> None:
    """`m`'s tsconfig becomes a hub that names `sub`: tsc 5.9.3 `--showConfig` lists no
    file of `m` then, and `sub` takes `m`'s place among the members. The change rebuilds
    every member, and m.ts, which no member owns now, is retired."""
    repo, base = _layout(
        tmp_path,
        {
            "tsconfig.json": json.dumps(
                {"files": [], "references": [{"path": "packages/m"}, {"path": "packages/lib"}]}
            ),
            "packages/m/tsconfig.json": json.dumps({"include": ["src"]}),
            "packages/m/src/m.ts": "export function m() {}\n",
            "packages/m/sub/tsconfig.json": json.dumps({"include": ["."]}),
            "packages/m/sub/s.ts": "export function s() {}\n",
            "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
            "packages/lib/src/b.ts": "export function b() {}\n",
        },
    )
    (repo / "packages/m/tsconfig.json").write_text(
        json.dumps({"files": [], "references": [{"path": "sub"}]})
    )
    head = _commit(repo, "m turns into a hub")
    delta = _compiled_delta(tmp_path, repo, base, head)
    assert [f["path"] for f in delta["files"]] == ["packages/lib/src/b.ts", "packages/m/sub/s.ts"]
    assert delta["deleted_files"] == ["packages/m/src/m.ts"]


# No root tsconfig: scip-typescript indexes each package, a's then b's. A root project with
# references is no single process: discovery names each project it references, and the
# root's own files, as members, and one whose config does not load is a failed member.
_ONE_PROCESS_LAYOUT = {
    "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
    "package.json": '{"name": "root", "private": true}\n',
    "packages/a/package.json": '{"name": "a"}\n',
    "packages/a/tsconfig.json": json.dumps({"include": ["."]}),
    "packages/a/a.ts": "export function a() {}\n",
}


# b's tsconfig at the window's head, and the diagnostic scip-typescript prints for it: an
# option tsc 5.9.3 rejects, an `extends` of a missing file, or a config that loads and
# names none of b's files.
_B_CONFIGS = {
    "unknown-option": ({"compilerOptions": {"strictt": True}, "include": ["."]}, "TS5025"),
    "missing-extends": ({"extends": "./missing.json", "include": ["."]}, "TS5083"),
    "loads-without-b": ({"include": ["src"]}, ""),
}


@pytest.mark.parametrize("config", sorted(_B_CONFIGS))
@pytest.mark.parametrize("window", ["config", "full"])
def test_a_root_pass_keeps_the_rows_of_a_project_whose_config_does_not_load(
    tmp_path: Path, config: str, window: str
) -> None:
    """With no member list one indexer process indexes every project. When b's tsconfig
    gains an option tsc 5.9.3 rejects (TS5025) or an `extends` of a missing file (TS5083),
    scip-typescript 0.4.0 prints the diagnostic on stdout, indexes nothing of b and exits 0
    on the other project's documents. The pass succeeds and lists b.ts as failed, as a
    failed member's file: skipped, its rows kept and marked stale, where a config window's
    `--rebuilt-files` or a full pass's `gone_documents` would have retired them. When b's
    config loads and names none of b's files, the pass retires b.ts as before."""
    from server.code.app.index.compiler_tier import SKIPPED_WARNING, gone_documents
    from server.code.app.index.delta_file import open_delta

    repo, base = _layout(
        tmp_path,
        {
            **_ONE_PROCESS_LAYOUT,
            "packages/b/package.json": '{"name": "b"}\n',
            "packages/b/tsconfig.json": json.dumps({"include": ["."]}),
            "packages/b/b.ts": "export function b() {}\n",
        },
    )
    other = "packages/a/a.ts"
    delta = _compiled_delta(tmp_path, repo, "--full", base)
    assert sorted(f["path"] for f in delta["files"]) == sorted([other, "packages/b/b.ts"])
    tsconfig, diagnostic = _B_CONFIGS[config]
    (repo / "packages/b/tsconfig.json").write_text(json.dumps(tsconfig))
    head = _commit(repo, "b's config changes")
    proc = _compiled_status(tmp_path, repo, base if window == "config" else "--full", head)
    assert proc.returncode == 0, proc.stderr
    delta = json.loads((tmp_path / "delta.json").read_text())
    assert [f["path"] for f in delta["files"]] == [other]
    # the worker's first run retires what the delta neither holds nor skips
    gone = gone_documents(
        {other, "packages/b/b.ts"}, open_delta(tmp_path / "delta.json"), "typescript"
    )
    if diagnostic:
        assert f"error {diagnostic}: " in proc.stderr
        assert "a project's config did not load" in proc.stderr
        # the line the worker logs for each skipped document (`run_harness`)
        assert f"{SKIPPED_WARNING} 'packages/b/b.ts'" in proc.stderr
        assert delta["skipped_files"] == ["packages/b/b.ts"]
        assert delta["deleted_files"] == []
        assert gone == []
    else:
        assert "config did not load" not in proc.stderr
        assert delta["skipped_files"] == []
        assert delta["deleted_files"] == (["packages/b/b.ts"] if window == "config" else [])
        assert gone == ["packages/b/b.ts"]


def test_a_loaded_projects_call_into_a_file_it_excludes_converts_beside_an_unloadable_one(
    tmp_path: Path,
) -> None:
    """packages/a excludes src/gen, and src/a.ts calls the arrow constant `client` that
    src/gen/client.ts exports: no index holds client.ts, and a clean pass converts a.ts
    with its call held on the store's kind of `client`. packages/b's config then stops
    loading. client.ts and b.ts, which the index lacks, keep their rows, marked stale,
    yet neither is read as a file whose definitions the index lost: a.ts converts as in
    the clean pass instead of being skipped for as long as b's config does not load."""
    run = "scip-typescript npm a 0.0.0 src/`a.ts`/run()."
    client = "scip-typescript npm a 0.0.0 src/gen/`client.ts`/client."
    occurrences = tmp_path / "occurrences.json"
    occurrences.write_text(
        json.dumps(
            {
                "packages/a/src/a.ts": [
                    {"range": [1, 16, 19], "symbol": run, "roles": 1, "enclosing": [1, 0, 3, 1]},
                    {"range": [2, 9, 15], "symbol": client},
                ]
            }
        )
    )
    repo, base = _layout(
        tmp_path,
        {
            "pnpm-workspace.yaml": 'packages:\n  - "packages/*"\n',
            "package.json": '{"name": "root", "private": true}\n',
            "packages/a/package.json": '{"name": "a", "version": "0.0.0"}\n',
            "packages/a/tsconfig.json": json.dumps({"include": ["src"], "exclude": ["src/gen"]}),
            "packages/a/src/a.ts": (
                'import { client } from "./gen/client";\n'
                "export function run() {\n  return client();\n}\n"
            ),
            "packages/a/src/gen/client.ts": "export const client = () => 1;\n",
            "packages/b/package.json": '{"name": "b", "version": "0.0.0"}\n',
            "packages/b/tsconfig.json": json.dumps({"include": ["."]}),
            "packages/b/b.ts": "export function b() {}\n",
        },
    )
    env = {"SCIP_OCCURRENCES": str(occurrences)}

    def held(delta: dict[str, Any]) -> list[tuple[str, str, str]]:
        return [
            (f["path"], e["edge_kind"], e["to_qualified_name"])
            for f in delta["files"]
            for e in f.get("held_edges", [])
        ]

    clean = _compiled_delta(tmp_path, repo, "--full", base, env)
    assert held(clean) == [("packages/a/src/a.ts", "calls", "packages.a.src.gen.client::client")]
    assert clean["skipped_files"] == []
    (repo / "packages/b/tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"strictt": True}, "include": ["."]})
    )
    head = _commit(repo, "b's config does not load")
    for window in (base, "--full"):
        delta = _compiled_delta(tmp_path, repo, window, head, env)
        assert [f["path"] for f in delta["files"]] == ["packages/a/src/a.ts"]
        assert held(delta) == held(clean)
        assert delta["skipped_files"] == ["packages/a/src/gen/client.ts", "packages/b/b.ts"]
        assert delta["deleted_files"] == []


def _nested_repo(tmp_path: Path) -> Path:
    """An umbrella over an umbrella: the root references `packages`, whose own
    tsconfig is a second umbrella over `app` and `lib`."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps({"files": [], "references": [{"path": "packages"}]}),
        "packages/tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "app"}, {"path": "lib"}]}
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def test_delta_nested_umbrella_config_reindexes_every_member(tmp_path: Path) -> None:
    """A change to the config `discover` walked (the nested umbrella's
    `packages/tsconfig.json`) can add or remove members, so it counts as
    shared: it selects every member and converts the full member indexes."""
    repo = _nested_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/tsconfig.json").write_text(
        json.dumps(
            {
                "files": [],
                "compilerOptions": {"strict": True},
                "references": [{"path": "app"}, {"path": "lib"}],
            }
        )
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "drop lib")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/lib"]
    assert (tmp_path / "delta.json").is_file()
    convert_args = _convert_args(log)
    assert "--full" in convert_args
    assert "--changed-files" not in convert_args
    assert "--base" in convert_args


def test_delta_root_config_rebuild_is_converted_as_a_full_pass(tmp_path: Path) -> None:
    """A root tsconfig change that retires a member reindexes and converts every
    member `discover` still finds, so the pass speaks for the whole tier: the
    converter marks it full, and the worker retires the retired member's rows."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "tsconfig.json").write_text(
        json.dumps({"files": [], "references": [{"path": "packages/app"}]})
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "drop lib")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    # `packages/lib` left the root's references, so discovery no longer names
    # it: the pass converts every member it does find, marked full, and the
    # worker retires the retired member's rows from the live set.
    assert _targets(_runs(log)) == ["packages/app"]
    assert "--full" in _convert_args(log)


def test_delta_member_config_rebuild_is_not_a_full_pass(tmp_path: Path) -> None:
    """One member's config reindexes that member alone: the pass says nothing
    about the others, so it must not be marked full."""
    repo = _repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/tsconfig.json").write_text(json.dumps({"include": ["src", "extra"]}))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "member config")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]
    assert "--full" not in _convert_args(log)


def test_delta_json_fixture_change_does_not_break_the_filter(tmp_path: Path) -> None:
    """A window touching a JSON array fixture (`[1, 2]` at BASE) and a
    member's TypeScript must select that member and convert: the filter
    reads a changed config at BASE, and a JSON array is no config, even
    under a tsconfig's name, so it must be skipped, not raised on, or the
    pass dies before selecting anyone and the watermark never advances."""
    repo = _repo(tmp_path)
    fixture = repo / "fixtures"
    fixture.mkdir()
    (fixture / "rows.json").write_text("[1, 2]\n")
    (fixture / "tsconfig.json").write_text("[1, 2]\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "fixture")
    base = _git(repo, "rev-parse", "HEAD")
    (fixture / "rows.json").write_text("[1, 2, 3]\n")
    (fixture / "tsconfig.json").write_text("[1, 2, 3]\n")
    (repo / "packages/app/src/a.ts").write_text("export const a = 2;\n")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "fixture + ts")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app"]
    assert (tmp_path / "delta.json").is_file()


def test_delta_expanded_hub_config_only_rebuilds_every_member(tmp_path: Path) -> None:
    """End to end: the root references `app`, `app/hub/build.json` and
    `other`; the window changes only the hub's reference (`../../a` to
    `../../b`), swapping a member. The hub is no member and no tsconfig: as
    an umbrella config the member list is read from it keeps the full set,
    and as a config the root references `has-config` counts it, so the
    window is a config-only rebuild of the full set: `b` runs, `a`'s rows
    retire on the full pass."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "app"},
                    {"path": "app/hub/build.json"},
                    {"path": "other"},
                ],
            }
        ),
        "app/tsconfig.json": json.dumps({"include": ["src"]}),
        "app/src/a.ts": "export const a = 1;\n",
        "app/hub/build.json": json.dumps({"files": [], "references": [{"path": "../../a"}]}),
        "other/tsconfig.json": json.dumps({"include": ["src"]}),
        "other/src/c.ts": "export const c = 1;\n",
        "a/tsconfig.json": json.dumps({"include": ["src"]}),
        "a/src/b.ts": "export const b = 1;\n",
        "b/tsconfig.json": json.dumps({"include": ["src"]}),
        "b/src/d.ts": "export const d = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "app/hub/build.json").write_text(
        json.dumps({"files": [], "references": [{"path": "../../b"}]})
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "hub swaps member")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["app", "b", "other"]
    convert_args = _convert_args(log)
    assert "--full" in convert_args
    assert "--changed-files" not in convert_args


def test_delta_collapsed_top_level_hub_reindexes_every_member(tmp_path: Path) -> None:
    """The root references a hub directly; the window collapses the hub into
    a leaf, so discovery's members swap from `[a, b, other]` to `[hub, other]`
    by that one file. The filter reads the hub's config at BASE, sees an
    umbrella there, and keeps every member HEAD finds — a full pass retires
    `a`'s and `b`'s rows. Without the BASE read the pass would index `hub`
    alone and leave them live."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "hub"}, {"path": "other"}]}
        ),
        "hub/tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "../a"}, {"path": "../b"}]}
        ),
        "hub/src/h.ts": "export const h = 1;\n",
        "a/tsconfig.json": json.dumps({"include": ["src"]}),
        "a/src/a.ts": "export const a = 1;\n",
        "b/tsconfig.json": json.dumps({"include": ["src"]}),
        "b/src/b.ts": "export const b = 1;\n",
        "other/tsconfig.json": json.dumps({"include": ["src"]}),
        "other/src/c.ts": "export const c = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "hub/tsconfig.json").write_text(json.dumps({"include": ["src"]}))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "hub collapses")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["hub", "other"]
    convert_args = _convert_args(log)
    assert "--full" in convert_args
    assert "--changed-files" not in convert_args


def _hub_repo(tmp_path: Path) -> Path:
    """A root referencing a member, a hub inside that member, and a sibling:
    `packages/app/hub` is an umbrella whose references name members outside
    `app`."""
    repo = tmp_path / "repo"
    files = {
        "tsconfig.json": json.dumps(
            {
                "files": [],
                "references": [
                    {"path": "packages/app"},
                    {"path": "packages/app/hub"},
                    {"path": "packages/other"},
                ],
            }
        ),
        "packages/app/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/app/src/a.ts": "export const a = 1;\n",
        "packages/app/hub/tsconfig.json": json.dumps(
            {"files": [], "references": [{"path": "../../lib"}]}
        ),
        "packages/other/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/other/src/c.ts": "export const c = 1;\n",
        "packages/lib/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/lib/src/b.ts": "export const b = 1;\n",
        "packages/extra/tsconfig.json": json.dumps({"include": ["src"]}),
        "packages/extra/src/d.ts": "export const d = 1;\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", str(repo))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return repo


def test_delta_hub_inside_a_member_reindexes_every_member(tmp_path: Path) -> None:
    """The hub's reference swaps a member (discovery walked `[app, lib, other]`,
    then `[app, extra, other]`). The hub sits below the member `packages/app`,
    so a rule keyed on member scopes owns it for `app` alone and the window
    selects only `app`: `lib` stays live and `extra` is never indexed. The
    hub is an umbrella config the member list is read from, so the selector
    keeps the full set: every member `discover` still finds is reindexed as a
    full pass and the worker retires the departing member's rows."""
    repo = _hub_repo(tmp_path)
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "packages/app/hub/tsconfig.json").write_text(
        json.dumps({"files": [], "references": [{"path": "../../extra"}]})
    )
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "hub swaps member")
    head = _git(repo, "rev-parse", "HEAD")
    log = _run(tmp_path, repo, base, head)
    assert _targets(_runs(log)) == ["packages/app", "packages/extra", "packages/other"]
    convert_args = _convert_args(log)
    assert "--full" in convert_args
    assert "--changed-files" not in convert_args


def test_a_pass_that_cannot_read_the_compiler_stops_before_indexing(tmp_path: Path) -> None:
    """scip-typescript ships the compiler the harness reads project file lists
    with: without it there is no index, so the pass stops with a message."""
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    proc, log = _run_status(
        tmp_path, repo, "--full", head, {"SCIP_TS_NODE": str(tmp_path / "no-node")}
    )
    assert proc.returncode != 0
    assert "cannot read the TypeScript projects" in proc.stderr
    assert _runs(log) == []
