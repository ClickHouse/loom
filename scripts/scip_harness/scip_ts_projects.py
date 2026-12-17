#!/usr/bin/env python3
"""Discover and narrow TypeScript projects for scip-typescript, through the
TypeScript compiler's own parser.

Membership is never reimplemented here: `tsconfig_files.mjs` runs one node
process over every tsconfig of the checkout and returns, per config, the
`fileNames`, `projectReferences` and parse diagnostics the compiler itself
produces. This module turns that oracle into the tier's three questions:

* `discover` — an umbrella (solution-style) root — references with no files of
  its own, or an ancestor whose parsed files are covered by member configs
  beneath it — expands to those members, plus a generated root member listing
  only its own residual files, if any. scip-typescript loads every referenced
  project in one process and can exhaust the heap on such a root, so the
  harness indexes the members instead.
* `filter` — a changed path selects the projects whose parsed `fileNames` hold
  it. A config change selects its owning project and the projects that
  reference it; a change to a config that was an umbrella at BASE, or one no
  project owns, keeps the full set, as does a shared config or lockfile.
* `plan` — each project of the members' reference closures runs once; a
  project with references runs through a generated config that extends it
  without them, and the merge is told which members' walks reached each run.

When node or the typescript package cannot be read, the oracle falls back
conservatively and logs: discovery reads the raw JSON for references and
treats the root as a regular project, and the filter selects by directory
scope — the shape the tree shows, never a guess at the compiler's include
semantics.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

_HERE = Path(__file__).resolve().parent
_ORACLE = _HERE / "tsconfig_files.mjs"
TS_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
LOCKFILE_NAMES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
    "npm-shrinkwrap.json",
}
ROOT_SHARED_NAMES = {
    "package.json",
    "pnpm-workspace.yaml",
    "lerna.json",
    "nx.json",
    "turbo.json",
    "rush.json",
}

# A generated config beside the one it extends, under a fresh name: a leading
# dot keeps it out of `*` globs, and the harness removes only what it wrote.
NO_REFERENCES_PREFIX = ".scip-norefs."
ROOT_MEMBER_PREFIX = ".scip-root."

_TRAILING_COMMA = re.compile(r",(\s*[}\]])")  # string-blind; see strip_trailing_commas


def _log(message: str) -> None:
    print(f">> ts oracle: {message}", file=sys.stderr)


# ---------------------------------------------------------------------------
# the conservative reader (used only when the oracle cannot run)
# ---------------------------------------------------------------------------


def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments without treating text inside strings as comments."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    escape = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in "\n\r":
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = min(i + 2, n)
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def strip_trailing_commas(text: str) -> str:
    """Drop the commas TypeScript's JSONC reader allows before a closer, keeping
    commas inside strings: `"@/*",` ends an entry, `"a,b"` is one path."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == '"':
                    break
                j += 1
            out.append(text[i : j + 1])
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return _TRAILING_COMMA.sub(r"\1", "".join(out))


def parse_tsconfig_text(text: str) -> dict[str, Any]:
    """A tsconfig's text as a mapping — the conservative reading, used only
    where the oracle cannot run. Raises ValueError when it is not one."""
    data = json.loads(strip_trailing_commas(strip_jsonc(text.removeprefix("\ufeff"))))
    if not isinstance(data, dict):
        raise ValueError("tsconfig is not a JSON object")
    return data


def load_tsconfig(path: Path) -> dict[str, Any]:
    return parse_tsconfig_text(path.read_text(encoding="utf-8-sig"))


def is_umbrella_tsconfig(data: dict[str, Any]) -> bool:
    """The shape of a solution-style config, read from its text alone: the
    conservative check a BASE config gets when the oracle cannot parse it."""
    references = data.get("references")
    if not isinstance(references, list) or not references:
        return False
    files = data.get("files")
    include = data.get("include")
    return (files == [] and include in (None, [])) or (files is None and include == [])


# ---------------------------------------------------------------------------
# the oracle: one node process over every tsconfig of the checkout
# ---------------------------------------------------------------------------


def _toolchain_typescript_dir() -> str | None:
    """Where the TypeScript tier installs the typescript package scip-typescript
    runs on: an explicit override, else the toolchain prefix's node_modules."""
    override = os.environ.get("SCIP_TS_ORACLE_TYPESCRIPT")
    if override:
        return override
    prefix = os.environ.get("LOOM_CODE_TOOLCHAIN_PREFIX") or os.path.join(
        str(_HERE.parents[1]), "var", "code-toolchains"
    )
    installed = os.path.join(prefix, "lib", "loom-node-tools", "node_modules")
    return installed if os.path.isdir(installed) else None


def run_oracle(
    checkout: Path, configs: list[str], typescript: str | None = None
) -> dict[str, Any] | None:
    """The oracle's JSON for every config, or None when node or the typescript
    package could not be read at all — the conservative fallback."""
    node = os.environ.get("SCIP_TS_NODE") or shutil.which("node")
    if not node:
        _log("node is not on PATH — reading the tree conservatively")
        return None
    if typescript is None:
        typescript = _toolchain_typescript_dir()
    argv = [node, str(_ORACLE)]
    if typescript:
        argv += ["--typescript", typescript]
    argv += [str(checkout), *configs]
    try:
        proc = subprocess.run(argv, capture_output=True, check=False, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as err:
        _log(f"the oracle could not run ({err}) — reading the tree conservatively")
        return None
    if proc.stderr:
        for line in proc.stderr.decode("utf-8", "replace").splitlines():
            if line:
                print(f">> ts oracle: {line}", file=sys.stderr)
    try:
        payload: dict[str, Any] = json.loads(proc.stdout.decode("utf-8", "replace"))
    except ValueError:
        _log("the oracle returned no JSON — reading the tree conservatively")
        return None
    if payload.get("fallback"):
        _log(f"{payload['fallback']} — reading the tree conservatively")
        return None
    return payload


def _tracked_paths(root: Path) -> list[str] | None:
    """The paths `git` tracks under `root`, or None outside a repository. A
    member is a directory whose tsconfig the commit holds, so a stub or a
    leftover config a killed pass left in the working tree never adds one.
    `core.quotePath=false` and `-z` carry a name whole, and one that is not
    UTF-8 is dropped as the window's list drops it."""
    try:
        out = subprocess.run(
            [
                "git",
                "-c",
                "core.quotePath=false",
                "-C",
                str(root),
                "ls-files",
                "-z",
                "--recurse-submodules",
            ],
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from utf8_paths import utf8_names

    return list(utf8_names(name for name in out.split(b"\0") if name))


def _is_tsconfig_name(name: str) -> bool:
    return name.startswith("tsconfig") and name.endswith(".json")


def _tsconfig_paths(checkout: Path) -> list[str]:
    """Every tracked tsconfig*.json of the checkout (outside a repository the
    working tree stands in), node_modules and hidden directories left out:
    the configs the tier may care about."""
    out: set[str] = set()
    tracked = _tracked_paths(checkout)
    if tracked is not None:
        for name in tracked:
            rel = posix_path(name)
            parts = rel.split("/")
            if _is_tsconfig_name(parts[-1]) and not any(
                part in ("node_modules", "") or part.startswith(".") for part in parts[:-1]
            ):
                out.add(rel)
    else:
        for dirpath, dirnames, filenames in os.walk(checkout):
            dirnames[:] = [
                name for name in dirnames if name != "node_modules" and not name.startswith(".")
            ]
            for name in filenames:
                if _is_tsconfig_name(name):
                    rel = os.path.relpath(os.path.join(dirpath, name), checkout)
                    out.add(posix_path(rel))
    return sorted(out)


class _Tree:
    """The oracle's answer for one checkout, keyed by config path."""

    def __init__(self, configs: dict[str, dict[str, Any]], fallback: str | None = None) -> None:
        self.configs = configs
        self.fallback = fallback

    def entry(self, rel: str) -> dict[str, Any] | None:
        return self.configs.get(posix_path(rel))


def load_tree(checkout: Path, typescript: str | None = None) -> _Tree:
    """Parse every tsconfig of the checkout once. A tree with `fallback` set is
    the conservative reading: raw JSON for references, empty file sets. A
    reference may name a config no tsconfig is named (`app/hub/build.json`):
    the parsed references name those files, and a second pass reads them too,
    so discovery sees a hub whatever its member named it."""
    checkout = checkout.resolve()
    paths = _tsconfig_paths(checkout)
    payload = run_oracle(checkout, paths, typescript)
    if payload is None:
        return _Tree(configs={}, fallback="the oracle could not read the tree")
    configs: dict[str, dict[str, Any]] = {}

    def absorb(records: list[Any]) -> None:
        for entry in records:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                configs[posix_path(entry["path"])] = _normalize_entry(entry)

    absorb(payload.get("configs") or [])
    for _round in range(4):
        named = {
            ref
            for entry in configs.values()
            if not _fatal_errors(entry)
            for ref in entry["projectReferences"]
            if ref.endswith(".json") and ref not in configs and (checkout / ref).is_file()
        }
        if not named:
            break
        extra = run_oracle(checkout, sorted(named), typescript)
        if extra is None or not extra.get("configs"):
            break
        before = len(configs)
        absorb(extra["configs"])
        if len(configs) == before:
            break
    return _Tree(configs=configs)


def _normalize_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """The oracle's record with list fields typed for the callers below."""

    def names(key: str) -> list[str]:
        value = entry.get(key)
        return [posix_path(str(item)) for item in value] if isinstance(value, list) else []

    outputs = entry.get("outputs")
    return {
        "path": posix_path(str(entry.get("path") or "")),
        "fileNames": names("fileNames"),
        "projectReferences": names("projectReferences"),
        "wildcardDirectories": names("wildcardDirectories"),
        "declaresFiles": bool(entry.get("declaresFiles", True)),
        "parsed": bool(entry.get("parsed", False)),
        "outputs": {str(k): posix_path(str(v)) for k, v in outputs.items()}
        if isinstance(outputs, dict)
        else {},
        "errors": [str(item) for item in entry.get("errors") or []],
    }


def _config_dir(rel: str) -> str:
    return posix_path(str(PurePosixPath(posix_path(rel)).parent))


def _under(directory: str, rel: str) -> bool:
    path = posix_path(rel)
    if directory in ("", "."):
        return True
    return path == directory or path.startswith(directory + "/")


def _referrers(
    tree: _Tree, projects: list[str], target: str, checkout: Path | None = None
) -> list[str]:
    """The members whose reference closure reaches the project `target` names."""
    wanted = posix_path(target)
    out: list[str] = []
    for project in projects:
        seen: set[str] = set()
        stack = [_member_config(project, checkout)]
        while stack:
            config = stack.pop()
            if config in seen:
                continue
            seen.add(config)
            entry = tree.entry(config)
            if entry is None:
                continue
            for ref in entry["projectReferences"]:
                ref_project = _reference_project(config, ref)
                # a reference to a directory names the project read through
                # that directory's tsconfig.json: the config path matches too
                if (
                    posix_path(ref_project) == wanted
                    or _member_config(ref_project, checkout) == wanted
                ):
                    out.append(project)
                    stack.clear()
                    break
                stack.append(_member_config(ref_project, checkout))
    return out


def _resolve_reference(config: str, ref: str) -> str:
    """The project a raw reference of `config` names, checkout-relative and
    normalized: `../b/tsconfig.build.json` beside `configs/a/x.json` is the
    member `b` names by `b/tsconfig.build.json`, not `configs/../b/...`."""
    resolved = os.path.normpath(posix_path(str(PurePosixPath(_config_dir(config), ref))))
    return posix_path(resolved) if resolved != "." else "."


def _reference_project(config: str, ref: str) -> str:
    """The project a reference of `config` names, checkout-relative. The
    oracle returns its references already resolved; the conservative reader
    resolved them through `_resolve_reference`, so one shape reaches every
    caller."""
    return posix_path(ref)


def _member_config(project: str, checkout: Path | None = None) -> str:
    """The config a member is indexed through: its own file, or the directory
    member's `tsconfig.json` (a generated target names its directory's config).
    A member *directory* named like a config (`x.json/`) is read through its
    own `tsconfig.json` whenever the checkout says it is a directory."""
    path = posix_path(project)
    if path in (".", ""):
        return "tsconfig.json"
    if path == "tsconfig.scip.json" or path.endswith("/tsconfig.scip.json"):
        return posix_path(str(PurePosixPath(path).parent / "tsconfig.json"))
    if path.endswith(".json") and checkout is not None and (checkout / path).is_dir():
        return f"{path}/tsconfig.json"
    if path.endswith(".json"):
        return path
    return f"{path.rstrip('/')}/tsconfig.json"


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------


class _Discovery:
    """One umbrella expansion: the members found and the configs expanded
    through, keyed by the tree (or its absence) the answers came from."""

    def __init__(self, checkout: Path, tree: _Tree) -> None:
        self.checkout = checkout
        self.tree = tree
        self.members: list[str] = []
        self.expanded: set[str] = set()

    def add(self, project: str) -> None:
        # A member owns its directory: an explicit config and that directory
        # are one project, but two sibling explicit configs are two projects.
        # The checkout root ('.') is its own config (tsconfig.json), distinct
        # from a root-level sibling config such as tsconfig.app.json.
        if project == "" or project in self.members:
            return
        if project == ".":
            config = _member_config(project, self.checkout)
            if any(_member_config(member, self.checkout) == config for member in self.members):
                return
            self.members.append(project)
            return
        scope = project_scope(project)
        for member in self.members:
            if project_scope(member) != scope:
                continue
            if project.endswith(".json") and member.endswith(".json"):
                continue
            return
        self.members.append(project)


def _is_workspace(root: Path) -> bool:
    """A pnpm workspace (a `pnpm-workspace.yaml`) or a yarn one (a `workspaces`
    field in the root `package.json`): the shapes `run_typescript_delta.sh`
    infers `--pnpm-workspaces` / `--yarn-workspaces` from today."""
    if (root / "pnpm-workspace.yaml").is_file():
        return True
    try:
        pkg = json.loads((root / "package.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(pkg, dict) and isinstance(pkg.get("workspaces"), (list, dict, str))


def _workspace_package_dirs(root: Path) -> list[str]:
    """Every package directory a pnpm or yarn workspace names that holds a
    `tsconfig.json`, sorted shallower first. scip-typescript indexes each of
    them under `--pnpm-workspaces` today, whether or not the root's `include`
    reaches it, so a package outside the root's `include` would lose its rows
    if the member list left it out."""
    if not _is_workspace(root):
        return []
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from scip_ts_paths import workspace_packages

    dirs = set()
    for _name, directory, _data in workspace_packages(root):
        if (directory / "tsconfig.json").is_file():
            dirs.add(posix_path(str(directory.relative_to(root))) or ".")
    dirs.discard(".")
    return sorted(dirs, key=lambda d: (d.count("/"), d))


def _fallback_config_paths(checkout: Path) -> list[str]:
    """The configs the conservative reader reads: every tracked tsconfig, plus
    every config a reference names by a name no tsconfig carries (a hub named
    `build.json`), as `load_tree` reads those in a second pass."""
    paths = set(_tsconfig_paths(checkout))
    named = set(paths)
    for _round in range(4):
        fresh: set[str] = set()
        for rel in named:
            try:
                data = load_tsconfig(checkout / rel)
            except (OSError, ValueError):
                continue
            for ref in data.get("references") or []:
                if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
                    continue
                target = _resolve_reference(rel, posix_path(str(ref["path"])))
                if (
                    target.endswith(".json")
                    and target not in paths
                    and (checkout / target).is_file()
                ):
                    fresh.add(target)
        if not fresh:
            break
        paths |= fresh
        named = fresh
    return sorted(paths)


def _fallback_entries(checkout: Path, configs: list[str]) -> dict[str, dict[str, Any]]:
    """The conservative tree: each config's references as written, no file
    set — the oracle could not tell us what the compiler would load."""
    out: dict[str, dict[str, Any]] = {}
    for rel in configs:
        path = checkout / rel
        try:
            data = load_tsconfig(path)
        except (OSError, ValueError):
            out[rel] = {
                "path": rel,
                "fileNames": [],
                "projectReferences": [],
                "wildcardDirectories": [],
                "declaresFiles": False,
                "parsed": False,
                "outputs": {},
                "errors": ["the config could not be read"],
            }
            continue
        refs = [
            _resolve_reference(rel, posix_path(str(entry["path"])))
            for entry in data.get("references") or []
            if isinstance(entry, dict) and isinstance(entry.get("path"), str)
        ]
        out[rel] = {
            "path": rel,
            "fileNames": [],
            "projectReferences": refs,
            "wildcardDirectories": [],
            "declaresFiles": not (
                (data.get("files") == [] and data.get("include") in (None, []))
                or (data.get("files") is None and data.get("include") == [])
            ),
            "parsed": True,
            "outputs": {},
            "errors": [],
        }
    return out


_BENIGN_DIAGNOSTIC = "No inputs were found in config file"


def _fatal_errors(entry: dict[str, Any]) -> list[str]:
    """The diagnostics that stop the compiler reading the config; the empty
    program diagnostic (`No inputs were found in config file`) is benign."""
    return [error for error in entry["errors"] if not error.startswith(_BENIGN_DIAGNOSTIC)]


def _member_file_names(tree: _Tree, checkout: Path | None, member: str) -> set[str] | None:
    """The parsed file set of the config a member names; None when unknown."""
    if tree.fallback:
        return None
    entry = tree.entry(_member_config(member, checkout))
    if entry is None or not entry["parsed"] or _fatal_errors(entry) or not entry["fileNames"]:
        return None
    return set(entry["fileNames"])


def _covered_names(tree: _Tree, checkout: Path, members: list[str]) -> set[str]:
    """The union of members' parsed file sets: coverage by membership, never by
    directory prefix."""
    covered: set[str] = set()
    for member in members:
        covered.update(_member_file_names(tree, checkout, member) or ())
    return covered


def _is_solution_entry(entry: dict[str, Any]) -> bool:
    """A config the compiler loads with references and no files of its own,
    read from the fields `extends` never rewrites."""
    return (
        bool(entry["projectReferences"]) and not entry["declaresFiles"] and not _fatal_errors(entry)
    )


def _covered_umbrella(disc: _Discovery, entry: dict[str, Any], seen: set[str]) -> list[str] | None:
    """The members beneath an ancestor whose parsed files reach them; None
    when the ancestor is a regular project. A member is a parsed config under
    the ancestor's directory whose parsed file set intersects the ancestor's
    (its `include` reaches it and its `exclude` does not drop it), or a
    solution-style config beneath the ancestor expanding to reached members.
    A file no member's parsed file set covers is residual."""
    if _fatal_errors(entry) or not entry["fileNames"]:
        return None
    scope = _config_dir(entry["path"])
    deeper = sorted(
        (
            other
            for other in disc.tree.configs.values()
            if other["path"] != entry["path"]
            and _under(scope, other["path"])
            and _config_dir(other["path"]) != scope
        ),
        key=lambda other: other["path"].count("/"),
    )
    members: list[str] = []

    def reached(other: dict[str, Any]) -> bool:
        names = set(other["fileNames"])
        return any(name in names for name in entry["fileNames"])

    def reference_reached(other: dict[str, Any], ref: str) -> bool:
        project = _reference_project(other["path"], ref)
        names = _member_file_names(disc.tree, disc.checkout, project)
        return names is not None and any(name in names for name in entry["fileNames"])

    for other in deeper:
        if other["path"] in seen or _fatal_errors(other):
            continue
        if _is_solution_entry(other):
            if not any(
                _under(_config_dir(other["path"]), _reference_project(other["path"], ref))
                and reference_reached(other, ref)
                for ref in other["projectReferences"]
            ):
                continue
            disc.expanded.add(other["path"])
            nested = _Discovery(disc.checkout, disc.tree)
            nested.members = members
            _expand_references(nested, other["path"], seen)
            members = nested.members
            disc.expanded.update(nested.expanded)
            continue
        if not other["fileNames"] or not reached(other):
            continue
        member = (
            posix_path(str(PurePosixPath(other["path"]).parent))
            if other["path"].endswith("tsconfig.json")
            else other["path"]
        )
        if member not in members:
            members.append(member)
    covered = _covered_names(disc.tree, disc.checkout, members)
    if not any(name in covered for name in entry["fileNames"]):
        return None  # nothing beneath covers any of the ancestor's files
    return members


def _expand_references(disc: _Discovery, config: str, seen: set[str]) -> None:
    """The members a solution-style config's references name, nested umbrellas
    expanded in place. A reference to an unreadable or missing config is still
    a member: discovery stops at it, the indexer fails it, its rows stay."""
    entry = disc.tree.entry(config)
    if entry is None or config in seen:
        return
    seen.add(config)
    for ref in entry["projectReferences"]:
        project = _reference_project(config, ref)
        if posix_path(project).startswith("../") or posix_path(project) in ("", "."):
            _log(f"reference {config} -> {ref} is outside the checkout — left out")
            continue
        member_config = _member_config(project)
        member = disc.tree.entry(member_config)
        if member is not None and _is_solution_entry(member):
            disc.expanded.add(member_config)
            _expand_references(disc, member_config, seen)
            continue
        if member is not None and (covered := _covered_umbrella(disc, member, seen)):
            disc.expanded.add(member_config)
            for member_path in covered:
                disc.add(member_path)
            # the nested umbrella's own residual files: what no member's
            # parsed file set covers stays with the referenced project
            covered_files = _covered_names(disc.tree, disc.checkout, covered)
            if any(name not in covered_files for name in member["fileNames"]):
                disc.add(project)
            continue
        disc.add(project)


def discover_umbrella_projects(
    checkout: Path, tsconfig: Path | None = None, expanded: set[str] | None = None
) -> list[str]:
    """Member project directories or explicit tsconfig files of an umbrella
    root — its references, or the member configs covering its include — plus
    the root's own residual files as one more member; an empty list when the
    root is a regular project. `expanded` collects each config discovery read
    and expanded through, so a change to one can count as a walked change."""
    checkout = checkout.resolve()
    root = tsconfig or checkout / "tsconfig.json"
    if not root.is_file():
        return []
    tree = load_tree(checkout)
    if tree.fallback:
        tree.configs = _fallback_entries(checkout, _fallback_config_paths(checkout))
        return _fallback_discover(checkout, root, tree, expanded)
    try:
        root_rel = posix_path(str(root.resolve().relative_to(checkout)))
    except ValueError:
        return []
    entry = tree.entry(root_rel)
    if entry is None:
        return []
    if _fatal_errors(entry):
        _log(f"root tsconfig is not readable: {root} ({'; '.join(entry['errors'])})")
        return []
    disc = _Discovery(checkout, tree)
    seen: set[str] = set()
    if entry["projectReferences"]:
        _expand_references(disc, root_rel, seen)
    if covered := _covered_umbrella(disc, entry, seen):
        for member in covered:
            disc.add(member)
    for directory in _workspace_package_dirs(checkout):
        disc.add(directory)
    if not disc.members:
        return []  # the root names no member at all: a regular single project
    if entry["fileNames"] or entry["declaresFiles"]:
        # The root's own files are one more member, named by the checkout root
        # and scoped `.`: the plan runs it through a generated config listing
        # only the files no member covers, and the merge keeps from it only
        # what no member owns.
        disc.add(".")
    if expanded is not None:
        expanded.update(disc.expanded)
    return disc.members


def _fallback_discover(
    checkout: Path, root: Path, tree: _Tree, expanded: set[str] | None
) -> list[str]:
    """Conservative discovery: the raw references of a solution-shaped root,
    nested umbrellas expanded, and no member for the root's own files — the
    oracle could not tell which files those are, and a wrong member would
    drop documents the root pass used to keep."""
    try:
        root_rel = posix_path(str(root.resolve().relative_to(checkout)))
    except ValueError:
        return []
    entry = tree.entry(root_rel)
    if entry is None or _fatal_errors(entry) or not _is_solution_entry(entry):
        return []
    disc = _Discovery(checkout, tree)
    _expand_references(disc, root_rel, set())
    for directory in _workspace_package_dirs(checkout):
        disc.add(directory)
    if expanded is not None:
        expanded.update(disc.expanded)
    return disc.members


def expanded_config_paths(checkout: Path) -> set[str]:
    """The checkout-relative configs `discover` reads and expands through at
    HEAD: umbrellas a reference named, absent from the member list it returns.
    A change to one adds or removes members, so the filter and the config gate
    must know them by path, not by member name."""
    checkout = checkout.resolve()
    expanded: set[str] = set()
    discover_umbrella_projects(checkout, expanded=expanded)
    return expanded


# ---------------------------------------------------------------------------
# the delta filter
# ---------------------------------------------------------------------------


def posix_path(path: str) -> str:
    """Normalize slashes and a `./` prefix; keep a leading hidden-directory dot."""
    path = path.replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path


def project_scope(project: str) -> str:
    """Directory a discovered target owns: the file's parent for an explicit tsconfig.

    A root-level file such as tsconfig.app.json owns the checkout root ('.').
    An empty scope would make project_owns reject every document, and merge
    would drop the index for the common Vite/Angular solution-style layout.
    """
    path = posix_path(project).rstrip("/")
    if path.endswith(".json"):
        parent = str(PurePosixPath(path).parent)
        if parent in (".", ""):
            return "."
        return posix_path(parent)
    return path


def project_owns(project: str, relpath: str) -> bool:
    proj = project_scope(project)
    path = posix_path(relpath)
    if not proj:
        return False
    if proj == ".":
        return True
    return path == proj or path.startswith(proj + "/")


def scope_specificity(project: str) -> int:
    """Longer directory scopes win. The root scope '.' has length 1, which
    would otherwise tie a one-character member directory such as 'a'."""
    scope = project_scope(project)
    return 0 if scope in (".", "") else len(scope)


def is_typescript_path(relpath: str) -> bool:
    name = posix_path(relpath)
    return name.endswith(TS_SUFFIXES)


def is_shared_change(relpath: str) -> bool:
    path = posix_path(relpath)
    name = PurePosixPath(path).name
    if name in LOCKFILE_NAMES:
        return True
    if "/" in path:
        return False
    if name in ROOT_SHARED_NAMES:
        return True
    return name.startswith("tsconfig") and name.endswith(".json")


def is_project_config_change(relpath: str) -> bool:
    """A package manifest, lockfile, or tsconfig that can change resolution."""
    name = PurePosixPath(posix_path(relpath)).name
    if name in LOCKFILE_NAMES or name in ROOT_SHARED_NAMES:
        return True
    return name.startswith("tsconfig") and name.endswith(".json")


def is_index_trigger(relpath: str) -> bool:
    """A path that should select its owning member for (re)indexing."""
    return is_typescript_path(relpath) or is_project_config_change(relpath)


def is_member_config_change(
    relpath: str, projects: list[str], expanded: set[str] | None = None
) -> bool:
    """A change that can rebuild a member: `is_project_config_change` or an
    explicit member's own config whatever it is named (`app/build.json`,
    `web/jsconfig.json`), or a config `discover` expanded through at HEAD
    (`expanded`). A member *directory* named `x.json` cannot collide: its
    changes ride under `x.json/`, never as the bare path."""
    return (
        is_project_config_change(relpath)
        or posix_path(relpath) in {_member_stop_config(project) for project in projects}
        or (expanded is not None and posix_path(relpath) in expanded)
    )


def _member_stop_config(project: str) -> str:
    """The config `discover` reads and stops at for a member: the explicit
    file a member named by a config is, or the directory member's own
    `tsconfig.json`."""
    path = posix_path(project)
    if path in (".", ""):
        return "tsconfig.json"
    return path if path.endswith(".json") else f"{path.rstrip('/')}/tsconfig.json"


def _owner_of(projects: list[str], relpath: str) -> str | None:
    """The member whose scope owns `relpath`, most specific first."""
    owners = [project for project in projects if project_owns(project, relpath)]
    return max(owners, key=scope_specificity) if owners else None


def _membership(
    tree: _Tree, projects: list[str], checkout: Path | None = None
) -> dict[str, list[str]] | None:
    """Each member's parsed file set, or None when the oracle could not read
    the tree — the caller then selects by directory scope."""
    if tree.fallback:
        return None
    out: dict[str, list[str]] = {}
    for project in projects:
        residual = _residual_files(tree, checkout, projects, project) if checkout else None
        if residual is not None:
            # the root's own member runs only the files no member beneath
            # covers: its run reads the generated config that lists those
            out[project] = list(residual)
            continue
        entry = tree.entry(_member_config(project, checkout))
        if entry is None:
            # a member with no config is indexed through a generated config
            # that reads only its own directory
            out[project] = []
        else:
            out[project] = entry["fileNames"]
    return out


def _dropped_reference(path: str, base: dict[str, Any], entry: dict[str, Any] | None) -> bool:
    """Whether the HEAD config names fewer reference targets than BASE did:
    the window retired a project whose documents entered this member's
    index, so another member's merge now competes for them."""
    base_refs = {
        _resolve_reference(path, posix_path(str(ref["path"])))
        for ref in base.get("references") or []
        if isinstance(ref, dict) and isinstance(ref.get("path"), str)
    }
    if not base_refs:
        return False
    head_refs = (
        set(entry["projectReferences"]) if entry is not None and not _fatal_errors(entry) else set()
    )
    return not base_refs.issubset(head_refs)


def _competing_emitters(
    membership: dict[str, list[str]], projects: list[str], project: str
) -> list[str]:
    """The other members that parse a file outside `project`'s directory
    which `project` parses too: a config-only rebuild of `project` converts
    its full index, and the merge would take the outside document from
    whichever emitter the full pass names first."""
    outside = [name for name in membership.get(project, []) if not project_owns(project, name)]
    if not outside:
        return []
    held = set(outside)
    return [
        other
        for other in projects
        if other != project and held.intersection(membership.get(other, []))
    ]


def _with_competing_emitters(
    membership: dict[str, list[str]], projects: list[str], chosen: list[str]
) -> list[str]:
    """`chosen` plus every member whose copy of an outside file competes with
    one of them, transitively: converting a whole index can emit a shared
    file whose other emitter shares another, and the merge must see the same
    emitters a full pass does."""
    out = list(chosen)
    index = 0
    while index < len(out):
        for other in _competing_emitters(membership, projects, out[index]):
            if other not in out:
                out.append(other)
        index += 1
    return out


def _config_relative_path(config: str, entry: str) -> str:
    """A path written in `config`, resolved against the config's directory."""
    return posix_path(os.path.normpath(posix_path(str(PurePosixPath(_config_dir(config)) / entry))))


def _explicit_config_files(config: str, data: dict[str, Any]) -> set[str] | None:
    """The config's file set when it is a plain explicit `files` list: no
    `extends`, no include patterns. None when the BASE/HEAD file set depends
    on include globs the raw JSON cannot resolve without the compiler."""
    if data.get("extends"):
        return None
    include = data.get("include")
    if include is not None:
        if not isinstance(include, list) or not all(isinstance(item, str) for item in include):
            return None
        if include:
            return None
    files = data.get("files")
    if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
        return None
    resolved: set[str] = set()
    for item in files:
        if "${configdir}" in item.lower():
            # `${configDir}` names this config's own directory (case-blind,
            # as TypeScript matches it), not a literal path segment.
            if not item.lower().startswith("${configdir}"):
                return None
            item = posix_path(_config_dir(config)) + "/" + item[len("${configDir}") :].lstrip("/")
        resolved.add(_config_relative_path(config, item))
    return resolved


def _head_file_names(
    path: str,
    tree: _Tree | None,
    checkout: Path | None,
    membership: dict[str, list[str]] | None,
    project: str,
    head_data: dict[str, Any] | None,
) -> set[str] | None:
    """The project's parsed file set at HEAD, or None when the oracle cannot tell."""
    if membership is not None and project in membership:
        return set(membership[project])
    if tree is not None and not tree.fallback:
        entry = tree.entry(_member_config(project, checkout))
        if entry is not None and entry["parsed"] and not _fatal_errors(entry):
            return set(entry["fileNames"])
    if head_data is not None:
        return _explicit_config_files(path, head_data)
    return None


def _raw_field_set(data: dict[str, Any], key: str) -> tuple[bool, set[str] | None]:
    value = data.get(key)
    if value is None:
        return True, None
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return True, set(value)
    return False, None


def _only_grows(base: dict[str, Any], head: dict[str, Any]) -> bool:
    """Whether HEAD's raw membership fields can only add files over BASE: no
    `extends` change, no base `files`/`include` entry removed, no `exclude`
    entry added, and no include introduced where BASE used the default glob."""
    if base.get("extends") != head.get("extends"):
        return False
    if base.get("compilerOptions") != head.get("compilerOptions"):
        # an option such as allowJs or outDir can shrink the parsed file set
        return False
    ok_base_files, base_files = _raw_field_set(base, "files")
    ok_head_files, head_files = _raw_field_set(head, "files")
    if not ok_base_files or not ok_head_files:
        return False
    if base_files is not None and (head_files is None or not base_files <= head_files):
        return False
    ok_base_inc, base_inc = _raw_field_set(base, "include")
    ok_head_inc, head_inc = _raw_field_set(head, "include")
    if not ok_base_inc or not ok_head_inc:
        return False
    if base_inc is None:
        if head_inc is not None:
            return False
    elif head_inc is None or not base_inc <= head_inc:
        return False
    ok_base_exc, base_exc = _raw_field_set(base, "exclude")
    ok_head_exc, head_exc = _raw_field_set(head, "exclude")
    if not ok_base_exc or not ok_head_exc:
        return False
    if base_exc is None:
        if head_exc is not None:
            return False
    elif head_exc is not None and not head_exc <= base_exc:
        return False
    return True


def _dropped_project_files(
    path: str,
    base: dict[str, Any],
    tree: _Tree | None,
    checkout: Path | None,
    membership: dict[str, list[str]] | None,
    project: str,
    head_data: dict[str, Any] | None,
) -> tuple[list[str], bool]:
    """(files BASE compiled that HEAD no longer includes, unknown). `unknown`
    is True when the BASE file set cannot be computed and the membership
    fields changed in a way that may have dropped files: only the full member
    set is then safe."""
    no_head_context = checkout is None and membership is None and (tree is None or tree.fallback)
    base_names = _explicit_config_files(path, base)
    if base_names is not None:
        if no_head_context:
            return [], False
        head_names = _head_file_names(path, tree, checkout, membership, project, head_data)
        if head_names is None:
            return [], True
        return sorted(base_names - head_names), False
    if head_data is None:
        if no_head_context:
            return [], False  # no HEAD context to compare against
        return [], True
    if all(
        base.get(key) == head_data.get(key) for key in ("files", "include", "exclude", "extends")
    ) and base.get("compilerOptions") == head_data.get("compilerOptions"):
        return [], False
    if _only_grows(base, head_data):
        return [], False
    return [], True


def _head_config_data(checkout: Path | None, path: str) -> dict[str, Any] | None:
    """HEAD's raw config content for a changed config path, or None."""
    if checkout is None:
        return None
    try:
        return load_tsconfig(checkout / path)
    except (OSError, ValueError):
        return None


def _closure_holds(
    tree: _Tree, projects: list[str], project: str, path: str, checkout: Path | None
) -> bool:
    """Whether a project of `project`'s reference closure parses `path`."""
    if tree.fallback:
        return False
    seen: set[str] = set()
    stack = [_member_config(project, checkout)]
    while stack:
        config = stack.pop()
        if config in seen:
            continue
        seen.add(config)
        entry = tree.entry(config)
        if entry is None:
            continue
        if path in entry["fileNames"]:
            return True
        stack += [
            _member_config(_reference_project(config, ref), checkout)
            for ref in entry["projectReferences"]
        ]
    return False


def _base_config(checkout: Path, base_rev: str, relpath: str) -> dict[str, Any] | None:
    """The config's parsed content at BASE, or None when BASE holds no
    readable copy of it (the file is new, git cannot read the rev, or it is
    not a JSON object — a fixture like `[1, 2]` is no config)."""
    proc = subprocess.run(
        ["git", "-C", str(checkout), "show", f"{base_rev}:{relpath}"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        return parse_tsconfig_text(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _with_referrers(
    projects: list[str], path: str, tree: _Tree, checkout: Path | None, selected: list[str]
) -> list[str]:
    """The projects a config change selects: the owning one, plus every
    project whose reference closure reaches it — the oracle's own answer for
    who reads this config."""
    out = list(selected)
    for referrer in _referrers(tree, projects, path, checkout):
        if referrer not in out:
            out.append(referrer)
    return out


def _config_selection(
    projects: list[str],
    path: str,
    tree: _Tree,
    base_configs: dict[str, dict[str, Any]] | None,
    expanded: set[str] | None,
    checkout: Path | None = None,
) -> list[str] | None:
    """The projects a config change selects, or None for the full set. A
    member's stop config is a leaf unless it was an umbrella at BASE (the
    collapse case); a config `discover` expanded through, or one that was an
    umbrella at BASE, adds and removes members and keeps the full set.
    Otherwise the oracle names the project: the owning scope plus every
    project whose reference closure reaches it."""
    stop = next((p for p in projects if path == _member_stop_config(p)), None)
    entry = tree.entry(path)
    if stop is not None:
        if base_configs is not None:
            base = base_configs.get(path)
            if base is not None and is_umbrella_tsconfig(base):
                return None  # the hub collapsed: only the full set retires its members
            if _dropped_reference(path, base or {}, entry):
                # the window retired a reference: the outside documents that
                # used to enter this member's index now belong to another
                # member's process, and only the full set rewrites them
                return None
            return _with_referrers(projects, path, tree, checkout, [stop])
        if entry is not None and entry["projectReferences"] and not entry["declaresFiles"]:
            # an umbrella now (references, no files of its own): its change
            # adds and removes members. A member that keeps its own files and
            # merely references a sibling is still a leaf — discovery stopped
            # at it for that member at BASE too.
            return None
        if "/" not in path:
            return [stop]  # a root tsconfig is shared already
        directory = _config_dir(path)
        if any(
            (scope := project_scope(project)) not in ("", ".")
            and project != stop
            and _under(scope, directory)
            for project in projects
        ):
            return None  # a stop config below another member may have collapsed
        return _with_referrers(projects, path, tree, checkout, [stop])
    if expanded is not None and path in expanded:
        return None
    if base_configs is not None and is_umbrella_tsconfig(base_configs.get(path, {})):
        return None  # a hub the window deleted: only the full set retires its members
    if tree.fallback:
        return None  # without the compiler, any deeper config may have been walked
    owner = _owner_of(projects, path)
    if entry is None or _fatal_errors(entry):
        # a deleted or unparsable config owns nothing at HEAD: its directory's
        # project, else the full set — an unparsable file names no references,
        # so only a config that parsed and kept references may have been walked
        return [owner] if owner is not None else None
    if entry["projectReferences"]:
        # a config with references is one discovery may have walked, and only
        # the full set retires the members it expanded
        return None
    return _with_referrers(projects, path, tree, checkout, [owner] if owner else []) or None


def select_projects_for_delta(
    projects: list[str],
    changed_paths: list[str],
    base_configs: dict[str, dict[str, Any]] | None = None,
    expanded: set[str] | None = None,
    membership: dict[str, list[str]] | None = None,
    tree: _Tree | None = None,
    checkout: Path | None = None,
) -> list[str]:
    """Projects to index for this window. Shared config/lockfile changes keep
    the full set, and so does a config that adds or removes members (see
    `_config_selection`; `base_configs` holds each changed config's content at
    BASE, `expanded` the configs discovery expanded through). A changed file
    selects the projects whose parsed file set holds it, falling back to the
    owning scope when the oracle could not read the tree. A TypeScript path no
    member holds keeps the full set when the window also selects a project or
    changes a manifest or lockfile, and selects none when the window holds
    nothing else: the merge would drop it from every member's index."""
    if not projects:
        return []
    paths = [posix_path(path) for path in changed_paths]
    if any(is_shared_change(path) for path in paths):
        return list(projects)
    if tree is None:
        tree = (
            load_tree(checkout) if checkout is not None else _Tree(configs={}, fallback="no tree")
        )
        if membership is None and not tree.fallback:
            membership = _membership(tree, projects, checkout)
    selected: list[str] = []

    def keep_all() -> list[str]:
        return list(projects)

    stop_configs = {_member_stop_config(project) for project in projects}
    for path in paths:
        name = PurePosixPath(path).name
        walked = (
            (name.startswith("tsconfig") and name.endswith(".json"))
            or path in stop_configs
            or (expanded is not None and path in expanded)
            or (base_configs is not None and path in base_configs)
        )
        if walked:
            narrow = _config_selection(projects, path, tree, base_configs, expanded, checkout)
            if narrow is None:
                return keep_all()
            if base_configs is not None:
                base = base_configs.get(path)
                if base is not None:
                    head_data = _head_config_data(checkout, path)
                    for owner in [p for p in projects if _member_stop_config(p) == path]:
                        dropped, unknown = _dropped_project_files(
                            path, base, tree, checkout, membership, owner, head_data
                        )
                        if unknown:
                            return keep_all()
                        if dropped and membership is None:
                            return keep_all()
                        for name in dropped:
                            emitters = [
                                other
                                for other in projects
                                if membership is not None
                                and other != owner
                                and name in membership.get(other, [])
                            ]
                            if membership is not None and not emitters:
                                # the dropped path has no remaining emitter:
                                # only a full pass retires its live rows
                                return keep_all()
                            for other in emitters:
                                if other not in narrow:
                                    narrow.append(other)
            selected += [project for project in narrow if project not in selected]
            continue
        if not is_index_trigger(path):
            continue
        holders = [
            project
            for project in projects
            if membership is not None and path in membership.get(project, [])
        ]
        if not holders and membership is not None:
            # a referenced project outside the member set may hold the file:
            # its documents merge into the member that walks to it
            holders = [
                project
                for project in projects
                if _closure_holds(tree, projects, project, path, checkout)
            ]
        if not holders:
            # the file lies in no project's parsed set (or the oracle could
            # not read the tree): every member whose scope owns it, as before
            holders = [project for project in projects if project_owns(project, path)]
        selected += [project for project in holders if project not in selected]
    if membership is not None and any(
        is_member_config_change(path, projects, expanded) for path in paths
    ):
        selected = _with_competing_emitters(membership, projects, selected)
    unowned_ts = [
        path
        for path in paths
        if is_typescript_path(path)
        and _owner_of(projects, path) is None
        and (membership is None or not any(path in names for names in membership.values()))
    ]
    if unowned_ts and (
        selected or any(is_member_config_change(path, projects, expanded) for path in paths)
    ):
        # The converter reads definition kinds from the members it is given, so a
        # narrower set would write fewer `calls` edges for the owned files than the
        # full set does; an unowned manifest rebuilds every member, as before.
        return keep_all()
    return [project for project in projects if project in selected]


def _read_lines(path: Path | None) -> list[str]:
    """A `git_paths` list: NUL-separated names. A name may hold a newline, so the list is
    split on NUL only and nothing is stripped. A name that is not UTF-8 is dropped with a
    warning, as the converter drops it (`utf8_names`): no tier holds a row under one, so
    it selects no member."""
    if path is None or not path.is_file():
        return []
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from utf8_paths import utf8_names

    return list(utf8_names(name for name in path.read_bytes().split(b"\0") if name))


def member_emits_outside(tree: _Tree, checkout: Path, member: str, relpath: str) -> bool:
    """Whether `member`'s project can emit a document at `relpath` from
    outside its directory: the oracle's parsed file set holds it there. A
    member directory with no tsconfig is indexed through the generated
    `tsconfig.scip.json`, which reads only its own directory, so it emits
    nothing outside. Without the oracle the caller cannot tell: True."""
    if tree.fallback:
        return True
    config = _member_config(member, checkout)
    entry = tree.entry(config)
    if entry is None:
        target = checkout / posix_path(member)
        if config.endswith("/tsconfig.scip.json") or (
            target.is_dir() and not (checkout / config).is_file()
        ):
            return False  # the generated config reads only the member's directory
        return True  # a config that exists but could not be read may emit anything
    if _fatal_errors(entry):
        return True
    return relpath in entry["fileNames"] and not project_owns(member, relpath)


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------


class ProjectRun(NamedTuple):
    """One scip-typescript process over the project of `config`, named by
    `target`. With `drop_references` the process gets instead a generated config
    that extends `config` without its references, which `write_plan` creates.
    A `residual_files` run is a covered umbrella's own member: it runs a
    generated config listing exactly those files.

    `own` says the member ran alone in a single process before, so an empty run
    is still a failure; it is one question. `exclusive` says the run is a
    member's own project that no other member's merge reads, so a failure takes
    only that member's rows: another question, asked of the merge's pairs.
    `emitter` names the project that actually emitted the run's documents,
    when a merge pair follows another member's reference walk into it."""

    target: str
    config: Path
    drop_references: bool = False
    own: bool = False
    exclusive: bool = False
    emitter: str = ""
    residual_files: tuple[str, ...] | None = None


def _indexer_config(checkout: Path, root: str) -> Path:
    """The tsconfig scip-typescript reads for a project argument, as its
    `indexSingleProject` resolves it: a directory's tsconfig.json, else the path."""
    path = Path(os.path.normpath(os.path.join(checkout, root)))
    return path / "tsconfig.json" if path.is_dir() else path


def _walk_references(
    checkout: Path, tree: _Tree, root: str, seen: set[str]
) -> Iterator[tuple[str, bool]]:
    """Yield (project, has references) in the order scip-typescript 0.4.0
    indexes them for one target: references first, depth first, each argument
    string once per process. The oracle's parsed references drive the walk;
    without it the raw JSON does, the one field `extends` never rewrites."""
    if root in seen:
        return
    seen.add(root)
    config = _indexer_config(checkout, root)
    rel = _checkout_rel(checkout, config)
    entry = tree.entry(rel)
    if entry is not None and not entry["parsed"]:
        # the indexer fails on it, as it does inside a member's process
        yield root, False
        return
    if entry is not None and _fatal_errors(entry):
        # the diagnostics ride on a config the compiler still parsed, so its
        # references are walked and its own project still runs, as before
        references = [_reference_project(rel, ref) for ref in entry["projectReferences"]]
        for reference in references:
            yield from _walk_references(
                checkout, tree, os.path.join(str(checkout), reference), seen
            )
        yield root, bool(references)
        return
    if entry is not None:
        references = [_reference_project(rel, ref) for ref in entry["projectReferences"]]
        # the raw fields, not the parsed file set: a declared `include` with
        # no file on disk yet still runs the indexer's own walk
        has_files = entry["declaresFiles"]
        has_references = bool(entry["projectReferences"])
    else:
        if not config.is_file():
            return
        try:
            data: dict[str, Any] = load_tsconfig(config)
        except (OSError, ValueError):
            yield root, False  # the indexer fails on it, as it does in a member's process
            return
        references = []
        for ref in data.get("references") or []:
            if isinstance(ref, dict) and isinstance(ref.get("path"), str):
                references.append(_resolve_reference(rel, posix_path(str(ref["path"]))))
        files, include = data.get("files"), data.get("include")
        has_files = not (
            (files == [] and include in (None, [])) or (files is None and include == [])
        )
        has_references = bool(data.get("references"))
    for reference in references:
        # a reference is the absolute path it names, as the indexer's own walk
        # resolves it: a referenced project outside the member set is named by
        # that path, not by a checkout-relative member
        yield from _walk_references(checkout, tree, os.path.join(str(checkout), reference), seen)
    if has_files or not references:
        yield root, has_references


def _checkout_rel(checkout: Path, path: Path) -> str:
    try:
        return posix_path(str(path.resolve().relative_to(checkout)))
    except ValueError:
        return posix_path(str(path))


_GLOB_CHARS = re.compile(r"[*?]")


def _raw_files_stay_in(config: Path) -> bool:
    """The conservative reading, for when the compiler cannot be read: every
    `files`/`include` entry's literal prefix (the text before the first glob
    character — no glob is matched) lies in the config's directory, and the
    config extends nothing (an extended `include` is not readable here).
    Anything else may emit outside: the caller keeps the run."""
    try:
        data = load_tsconfig(config)
    except (OSError, ValueError):
        return False
    if data.get("extends"):
        return False
    directory = str(config.parent)
    for entry in [*(data.get("files") or []), *(data.get("include") or [])]:
        if not isinstance(entry, str):
            return False
        fixed = _GLOB_CHARS.split(entry, maxsplit=1)[0]
        path = os.path.normpath(os.path.join(config.parent, fixed))
        if path != directory and not path.startswith(directory + os.sep):
            return False
    return True


def _files_stay_in(tree: _Tree, checkout: Path, config: Path) -> bool:
    """Whether every file the project emits lies in the config's directory.
    The oracle answers this from the compiler's parsed file set; without it,
    the raw shape answers conservatively."""
    if tree.fallback:
        return _raw_files_stay_in(config)
    entry = tree.entry(_checkout_rel(checkout, config))
    if entry is None or not entry["parsed"]:
        return False  # an unreadable config proves nothing: the caller keeps its run
    if _fatal_errors(entry):
        return False  # an unreadable config proves nothing: the caller keeps its run
    directory = _checkout_rel(checkout, config.parent)
    # the parsed include globs resolve at the directory of the config that
    # declared them: one outside this project's directory may put documents
    # under the member whether or not a file matched yet
    return all(
        _under(directory, name) for name in [*entry["fileNames"], *entry["wildcardDirectories"]]
    )


def _merge_can_keep(
    tree: _Tree, checkout: Path, config: Path, member: str, known: list[str]
) -> bool:
    """Whether the merge can keep, for `member`, a document `config`'s project
    emits. When all of them lie in the project's directory, it cannot if that
    directory is outside the member's scope, or inside a known member more
    specific than `member`: that member owns every one of them."""
    if not config.is_relative_to(checkout):
        return True
    if not _files_stay_in(tree, checkout, config):
        return True
    directory = _checkout_rel(checkout, config.parent) or "."
    scope = project_scope(member)
    if not project_owns(member, directory) and not project_owns(directory, scope):
        return False
    return not any(
        project_owns(other, directory) and scope_specificity(other) > scope_specificity(member)
        for other in known
    )


def _emitting_project(checkout: Path, config: Path, root: str) -> str:
    """A referenced project that is not a member, named by its config relative
    to the checkout (a directory member by its directory) for merge tie-breaks."""
    try:
        rel = config.relative_to(checkout)
    except ValueError:
        return posix_path(str(root))
    if rel.name == "tsconfig.json" and str(rel.parent) != ".":
        return posix_path(str(rel.parent))
    return posix_path(str(rel))


def _is_root_member(target: str) -> bool:
    """The member named by the checkout root: the root's own files."""
    return posix_path(target).rstrip("/") in (".", "")


def _scope_beneath(scope: str, other: str) -> bool:
    """Whether `other`'s scope is strictly below `scope`; the root scope owns
    everything beneath it."""
    other_scope = project_scope(other)
    if other_scope in ("", ".") or other_scope == scope:
        return False
    return _under(scope, other_scope)


def _residual_files(
    tree: _Tree, checkout: Path, known: list[str], member: str
) -> tuple[str, ...] | None:
    """The files a covered umbrella member keeps for itself: its parsed file
    set minus every file its child members' parsed file sets hold. None when
    the oracle cannot tell, when the member has no child members (and is not
    the checkout root), or when nothing is left for a non-root member."""
    if tree.fallback:
        return None
    entry = tree.entry(_checkout_rel(checkout, _indexer_config(checkout, member)))
    if entry is None or _fatal_errors(entry) or not entry["fileNames"]:
        return None
    scope = project_scope(member)
    others = [other for other in known if other != member and _scope_beneath(scope, other)]
    if not others and not _is_root_member(member):
        return None
    covered: set[str] = set()
    for other in others:
        covered.update(_member_file_names(tree, checkout, other) or ())
    if not any(name in covered for name in entry["fileNames"]):
        return None  # no child compiles any of its files: a regular project
    residual = tuple(name for name in entry["fileNames"] if name not in covered)
    if not residual and not _is_root_member(member):
        return None
    return residual


def plan_project_runs(
    checkout: Path,
    targets: list[str],
    known: list[str] | None = None,
    tree: _Tree | None = None,
) -> tuple[list[ProjectRun], list[tuple[int, str]]]:
    """Runs for each project in the targets' reference closures, and the merge
    order: (run index, member) for every project each member's own process
    would have indexed, in that order, so the merge keeps the same documents.
    A pair whose documents the merge would drop is left out, and a project
    left with no pair does not run. `known` is the full member set the merge
    assigns ownership over (default: the targets).

    A run is `exclusive` when it is a member's own project and the pairs name
    that member alone. A member whose tsconfig references a sibling still runs
    alone: the generated config drops the reference, and the sibling's documents
    belong to the sibling's own run, so a failure here is that member's.

    `references` is the one tsconfig field `extends` does not inherit, so the
    generated config indexes the same files with the same options. A project
    outside the checkout, or a jsconfig.json (scip-typescript adds compiler
    options by that file name), runs as it is and still follows its references.
    """
    checkout = Path(os.path.abspath(checkout))
    known = targets if known is None else known
    tree = tree if tree is not None else load_tree(checkout)
    member_of = {_indexer_config(checkout, target): target for target in targets}
    runs: list[ProjectRun] = []
    own_config: list[bool] = []
    run_of: dict[Path, int] = {}
    merge: list[tuple[int, str]] = []
    for target in targets:
        residual = _residual_files(tree, checkout, known, target)
        if residual is not None:
            # A covered umbrella's own member (the root's or a nested one's):
            # its run reads the generated config that lists exactly these
            # files, so its walk is its own project alone, and ownership never
            # drops its documents — they are the ones no member owns. It never
            # ran alone before, so its empty is a real empty, and its failure
            # is the pass's, not one member's.
            config = _indexer_config(checkout, target)
            if not config.is_file():
                continue
            if config not in run_of:
                run_of[config] = len(runs)
                runs.append(ProjectRun(target, config, residual_files=tuple(residual)))
                own_config.append(False)
            merge.append((run_of[config], target))
            continue
        for root, has_references in _walk_references(checkout, tree, target, set()):
            config = _indexer_config(checkout, root)
            if not _merge_can_keep(tree, checkout, config, target, known):
                continue
            if config not in run_of:
                run_of[config] = len(runs)
                target_of_run = member_of.get(config, root)
                run = _project_run(checkout, target_of_run, config, has_references)
                # Only a member without references ran alone before: an empty one failed then too.
                runs.append(
                    run._replace(
                        own=config in member_of and not run.drop_references,
                        emitter=target_of_run
                        if config in member_of
                        else _emitting_project(checkout, config, root),
                    )
                )
                own_config.append(config in member_of)
            merge.append((run_of[config], target))
    readers: dict[int, set[str]] = {}
    for index, member in merge:
        readers.setdefault(index, set()).add(member)
    # A member's own project read by its own merge alone is nobody else's to lose.
    for index, own_project in enumerate(own_config):
        runs[index] = runs[index]._replace(
            exclusive=own_project and len(readers.get(index, ())) == 1
        )
    return runs, merge


def _project_run(checkout: Path, target: str, config: Path, has_references: bool) -> ProjectRun:
    drop = has_references and config.name != "jsconfig.json" and config.is_relative_to(checkout)
    return ProjectRun(target, config, drop)


def _write_generated(config: Path, prefix: str, spec: dict[str, Any]) -> Path:
    """Create a generated config beside `config` under a fresh name: a file
    already in the tree is never overwritten, and the harness removes only the
    file created here."""
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=f".{config.name}", dir=config.parent)
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:  # a created file must not outlive the attempt
        # fdopen that fails leaves the descriptor unowned; once it returns, the file
        # object closes it.
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)
        raise
    try:
        with handle:
            handle.write(json.dumps(spec) + "\n")
    except BaseException:  # a created file must not outlive the attempt
        # The caller removes only the paths this helper returned, so a partial file
        # goes here.
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def _write_without_references(config: Path) -> Path:
    """Create a config that extends `config`, beside it under a fresh name:
    `include` and `${configDir}` resolve from the same directory, and
    `references` is the field `extends` does not inherit."""
    return _write_generated(config, NO_REFERENCES_PREFIX, {"extends": f"./{config.name}"})


def _config_relative_files(checkout: Path, config: Path, names: tuple[str, ...]) -> tuple[str, ...]:
    """Checkout-relative parsed file names as entries of `config`'s generated
    sibling: `files` resolve against the generated config's directory."""
    return tuple(
        posix_path(os.path.relpath(os.path.join(str(checkout), name), str(config.parent)))
        for name in names
    )


def _write_root_member(config: Path, files: tuple[str, ...]) -> Path:
    """Create the covered umbrella's own member beside `config`: it extends
    the umbrella (no references) and lists exactly the files no member covers,
    so the run reads the same compiler options over only those files. The
    empty `include` is what makes that true: `extends` inherits the
    umbrella's `include`, which a `files` list alone would only be unioned
    with, and the run would compile the child-covered files too."""
    return _write_generated(
        config,
        ROOT_MEMBER_PREFIX,
        {"extends": f"./{config.name}", "files": list(files), "include": []},
    )


def write_plan(
    checkout: Path,
    targets: list[str],
    known: list[str] | None = None,
    tree: _Tree | None = None,
) -> list[tuple[str, ...]]:
    """Write the generated configs and return the plan as records of fields:
    `("config", path)` for each file written, `("index", run, target, own, exclusive)`
    for each run (own is 1 for a member that ran alone before, whose empty run still
    fails the pass; exclusive is 1 for a member's own project no other member's merge
    reads, whose failure is that member's alone), `("emitter", run, project)` when a
    run's documents enter a merge under another member's reference walk, and
    `("merge", run, member)` in merge order.

    A field is a path — a member directory or a generated config — so the caller writes
    them NUL-terminated: a tab or a newline in a directory's name is a byte of the path,
    not a field break, and a tab-separated plan cut `packages/li<TAB>b` at the tab."""
    checkout = Path(os.path.abspath(checkout))
    runs, merge = plan_project_runs(checkout, targets, known, tree)
    records: list[tuple[str, ...]] = []
    index: list[tuple[str, ...]] = []
    written: list[Path] = []
    try:
        for i, run in enumerate(runs):
            target = run.target
            if run.residual_files is not None:
                generated = _write_root_member(
                    run.config,
                    _config_relative_files(checkout, run.config, run.residual_files),
                )
                written.append(generated)
                records.append(("config", str(generated)))
                target = str(generated.relative_to(checkout))
            elif run.drop_references:
                generated = _write_without_references(run.config)
                written.append(generated)
                records.append(("config", str(generated)))
                target = str(generated.relative_to(checkout))
            index.append(("index", str(i), target, str(int(run.own)), str(int(run.exclusive))))
    except BaseException:
        # The caller learns of a config only from the returned plan: remove those written so far.
        for path in written:
            path.unlink(missing_ok=True)
        raise
    records.extend(index)
    for i, run in enumerate(runs):
        if run.emitter and any(
            member != run.emitter for pair_run, member in merge if pair_run == i
        ):
            records.append(("emitter", str(i), run.emitter))
    records.extend(("merge", str(i), member) for i, member in merge)
    return records


# ---------------------------------------------------------------------------
# the CLI the shell caller drives
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    discover = sub.add_parser("discover", help="print umbrella member directories")
    discover.add_argument("checkout", type=Path)

    filt = sub.add_parser("filter", help="narrow projects to the delta's changed paths")
    filt.add_argument("--changed-file-list", type=Path)
    filt.add_argument("--deleted-file-list", type=Path)
    filt.add_argument(
        "--base-rev",
        help="read each changed tsconfig's content at this rev, so a config that "
        "was an umbrella there (a hub that collapsed to a leaf) keeps every member",
    )
    filt.add_argument("--checkout", type=Path, help="checkout to parse and read BASE configs from")
    filt.add_argument("projects", nargs="*")

    shared = sub.add_parser(
        "has-shared",
        help="exit 0 if the window contains a shared config or lockfile",
    )
    shared.add_argument("--changed-file-list", type=Path)
    shared.add_argument("--deleted-file-list", type=Path)

    plan = sub.add_parser(
        "plan",
        help="write the generated configs and print the indexer runs for member targets",
    )
    plan.add_argument("checkout", type=Path)
    plan.add_argument(
        "--known-project",
        action="append",
        default=[],
        help="full member set the merge assigns ownership over (default: the targets)",
    )
    plan.add_argument("targets", nargs="*")

    config = sub.add_parser(
        "has-config",
        help="exit 0 if the window contains a package manifest, lockfile, tsconfig, "
        "or a discovered member's own config",
    )
    config.add_argument("--changed-file-list", type=Path)
    config.add_argument("--deleted-file-list", type=Path)
    config.add_argument(
        "--checkout",
        type=Path,
        help="checkout to discover expanded configs from, so a hub change that "
        "is no member's own config still sets the config-only rebuild",
    )
    config.add_argument(
        "projects",
        nargs="*",
        help="discovered members, so an explicit member config named something "
        "but tsconfig* (build.json, jsconfig.json) counts as its member's change",
    )

    args = parser.parse_args(argv)
    if args.cmd == "discover":
        projects = discover_umbrella_projects(args.checkout)
    elif args.cmd == "plan":
        # The plan's fields are NUL-terminated: see `write_plan`.
        for record in write_plan(args.checkout, list(args.targets), args.known_project or None):
            for field in record:
                sys.stdout.buffer.write(os.fsencode(field) + b"\0")
        return 0
    elif args.cmd == "has-shared":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        return 0 if any(is_shared_change(path) for path in changed) else 1
    elif args.cmd == "has-config":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        projects = list(args.projects)
        expanded = expanded_config_paths(args.checkout) if args.checkout else set()
        return (
            0 if any(is_member_config_change(path, projects, expanded) for path in changed) else 1
        )
    else:
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        changed = [posix_path(path) for path in changed]
        projects = list(args.projects)
        tree = load_tree(args.checkout) if args.checkout else _Tree(configs={}, fallback="no tree")
        # discovery reads every config a reference names, also in the
        # conservative reading: the configs it expanded through are known by
        # name either way, so a change to one counts as a walked change.
        expanded = expanded_config_paths(args.checkout) if args.checkout else None
        membership = _membership(tree, projects, args.checkout)
        base_configs: dict[str, dict[str, Any]] | None = None
        if args.base_rev and args.checkout is not None:
            # A config that was an umbrella at BASE and is a member's stop
            # config now collapsed the hub; one that is no config of any
            # member now was an expanded hub the window deleted. Either way
            # only the full set retires the members it expanded at BASE.
            base_configs = {}
            stop_configs = {_member_stop_config(p) for p in projects}
            for path in changed:
                name = PurePosixPath(path).name
                # only configs: a JSON fixture in the window is not one, and
                # loading it would hand a list to the umbrella test
                if (name.startswith("tsconfig") and name.endswith(".json")) or (
                    name.endswith(".json") and (path in stop_configs or path in (expanded or set()))
                ):
                    parsed = _base_config(args.checkout, args.base_rev, path)
                    if parsed is not None:
                        base_configs[path] = parsed
        projects = select_projects_for_delta(
            projects, changed, base_configs, expanded, membership, tree, args.checkout
        )
    # One NUL-terminated path per record: a member directory is a path, so a space, a
    # tab or a newline in it is a byte of the name, not a record break. The shell loads
    # the list with `mapfile -t -d ''`.
    for project in projects:
        sys.stdout.buffer.write(os.fsencode(project) + b"\0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
