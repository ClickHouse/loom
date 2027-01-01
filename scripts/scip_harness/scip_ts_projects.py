#!/usr/bin/env python3
"""Discover TypeScript projects for scip-typescript, through the TypeScript
compiler's own parser, and narrow them for a delta pass.

Membership is never reimplemented here: `tsconfig_files.mjs` runs one node
process over every tsconfig of the checkout and returns, per config, the
`fileNames`, `projectReferences` and parse diagnostics the compiler itself
produces. Without that compiler there is no index at all, so a pass that
cannot read it fails with a message. This module turns the oracle into:

* `discover`: an umbrella (solution-style) root, or an ancestor whose parsed
  files are covered by member configs beneath it, expands to those members,
  plus a generated root member listing only its own residual files, if any.
  scip-typescript loads every referenced project in one process and can
  exhaust the heap on such a root, so the harness indexes the members instead.
* `filter`: the members to reindex. The rule goes by directory: a changed
  path selects the member whose directory holds it, or whose directory a
  changed `package.json` above it is the nearest one to at either end of the
  window, a `package.json` link changing when the file it names does
  (`manifest_links`). A change to a shared config or lockfile, to an umbrella
  config the members are read from, to a config a project extends or reads a
  reference through (`extended_configs`), to a workspace package's `tsconfig.json`
  or `package.json` that makes it a member at one end of the window alone
  (`workspace_moved`), an added or deleted file that can move a member an
  umbrella's `include` covers (`covered_moved`), to a package's name or export
  targets (`exports_moved`), or to the files the workspace `paths` rewrite
  resolves its exports to, or the compiler resolves an export of a package a
  member reaches through a link in node_modules to, without the rewrite or for
  an entry it writes no alias of, by adding or deleting one or changing a
  link (`sources_moved`), keeps the full set, and so does a TypeScript path
  that no member's directory holds when the window also selects a member or
  changes a manifest, a lockfile, a tsconfig or a jsconfig. A window that moves an
  import a package's own files make by its name, or a `#` import, adds the members
  whose configs make it (`sources_moved_for`). A changed source
  that lies in no member's directory selects the members whose compiler file
  list holds it, a changed `package.json` those whose runs compile a file it is
  the nearest one to (`_scoped_runs`), and a changed or deleted config the
  members that run each project that can own a file it listed, or one a
  reference it dropped named (`taken_over`); a file it leaves to a project whose
  config scip-typescript refuses, which no run indexes, is written out for the
  converter to skip.
* `plan`: each project of the members' reference closures runs once; a
  project with references runs through a generated config that extends it
  without them, and the merge is told which members' walks reached each run.
* `same-name`: the tracked files a window's additions and deletions can take
  from or give back to an `include` wildcard: those of an added or deleted
  file's name beside it.
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import functools
import importlib
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Collection, Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple, NoReturn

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


# not a setting: the most configs the tree reads past the tracked tsconfig files, those a
# reference or an extends chain names. A directory link back into a hub's own directory
# names the hub again at each depth, and a few of them multiply the paths to it; a tree
# past this fails the pass, where a member list cut short would index too little.
MAX_REACHED_CONFIGS = 10_000


# The `exports` conditions TypeScript resolves an `extends` entry's package under, a
# CommonJS lookup with types. A `types@<range>` key applies when TypeScript's version is in
# the range, which the harness does not test: its target counts, and the config a project
# extends is unknown while it could come first (`_extended_place`).
_CONFIG_CONDITIONS = frozenset({"require", "types", "node", "default"})

# The targets a config lookup reads the `.json` file beside, in place of the target.
_CONFIG_BESIDE = (".d.ts", ".ts", ".js")

# The endings a `typesVersions` target names a file by, which TypeScript tries as it is.
# It tests the target as written, so one ending in `/` names none.
_EXTENSIONS = (".json", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")

# The path segments TypeScript rejects in an `exports` target after its leading `./`, and
# in the part of the subpath a star or a folder key fills in.
_UNEXPORTABLE = frozenset({".", "..", "node_modules"})

# The `imports` targets other than `./` ones that TypeScript resolves nothing for: one that
# starts with `../` or is rooted (`isRootedDiskPath`). It resolves any other as a module.
_NO_MODULE = re.compile(r"\.\./|[/\\]|[A-Za-z]:([/\\]|$)")

# A TypeScript suffix, a declaration's `.d.ts`, `.d.mts` or `.d.cts` whole: tsc names
# `view.ts`, `view.tsx` and `view.d.ts` alike when a wildcard keeps one file of a name,
# `view.d.tsx` like `view.d.d.ts`, and `view.D.ts` like `view.D.tsx`, since it reads a
# declaration's suffix in lower case only.
_TS_NAME = re.compile(
    r"((?-i:\.d\.(ts|mts|cts))|\.(ts|tsx|mts|cts|js|jsx|mjs|cjs))$", re.IGNORECASE
)


def _log(message: str) -> None:
    print(f">> ts oracle: {message}", file=sys.stderr)


def _rewrite() -> Any:
    """The workspace `paths` rewrite (`scip_ts_paths.py`, beside this file), whose reads of
    a config's and a `package.json`'s bytes the checks share."""
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    return importlib.import_module("scip_ts_paths")


def load_tsconfig(path: Path, raw: bytes | None = None) -> dict:
    """The JSON object in the file at `path`, or in `raw`, the file's bytes at a commit,
    read as TypeScript reads it (`scip_ts_paths.decoded`), with comments and trailing
    commas (`scip_ts_paths.jsonc`, which the rewrite reads a `package.json` by)."""
    rewrite = _rewrite()
    data = rewrite.jsonc(rewrite.decoded(path.read_bytes() if raw is None else raw))
    if data is None:
        raise ValueError(f"{path} holds no JSON")
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    return data


def is_umbrella_tsconfig(data: dict) -> bool:
    references = data.get("references")
    if not isinstance(references, list) or not references:
        return False
    files = data.get("files")
    include = data.get("include")
    if files == [] and include in (None, []):
        return True
    if files is None and include == []:
        return True
    return False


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


def run_oracle(checkout: Path, configs: list[str]) -> dict[str, Any]:
    """The oracle's JSON for every config. scip-typescript ships the compiler
    this reads, so a pass that cannot read it has no index to build: it stops."""

    def unreadable(why: str) -> NoReturn:
        raise SystemExit(f"scip_ts_projects: cannot read the TypeScript projects: {why}")

    node = os.environ.get("SCIP_TS_NODE") or shutil.which("node")
    if not node:
        unreadable("node is not on PATH")
    typescript = _toolchain_typescript_dir()
    argv = [node, str(_ORACLE), "--configs-from-stdin"]
    if typescript:
        argv += ["--typescript", typescript]
    argv += [str(checkout)]
    payload_in = b"\0".join(os.fsencode(config) for config in configs)
    try:
        proc = subprocess.run(argv, input=payload_in, capture_output=True, check=False, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as err:
        unreadable(f"the oracle could not run ({err})")
    if proc.stderr:
        for line in proc.stderr.decode("utf-8", "replace").splitlines():
            if line:
                print(f">> ts oracle: {line}", file=sys.stderr)
    try:
        payload: dict[str, Any] = json.loads(proc.stdout.decode("utf-8", "replace"))
    except ValueError:
        unreadable("the oracle returned no JSON")
    if payload.get("fallback"):
        unreadable(str(payload["fallback"]))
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

    def __init__(self, configs: dict[str, dict[str, Any]]) -> None:
        self.configs = configs
        self._ownership_cache: dict[tuple[str, tuple[str, ...]], dict[str, str]] = {}
        self._extended_cache: set[str] | None = None
        self._referenced_cache: set[str] | None = None

    def entry(self, rel: str) -> dict[str, Any] | None:
        return self.configs.get(posix_path(rel))


def load_tree(checkout: Path, extra_configs: list[str] | None = None) -> _Tree:
    """Parse every tsconfig of the checkout once. A
    reference or an extends chain may name a config no tsconfig is named
    (`app/hub/build.json`, `packages/base.json`): the parsed paths name those
    files, and a second pass reads them too, so discovery and delta selection
    see them whatever their name. So does a directory reference's `tsconfig.json`
    that git lists under no name, one a directory link leads to (`hubs` -> `one/`):
    the pass reads it at the path the reference reaches it by, where tsc reads its
    references from, and at the real path a leaf member is named by (`_real_member`).
    More than `MAX_REACHED_CONFIGS` of those fail the pass.
    `extra_configs` seeds the scan with configs
    the caller named explicitly (`SCIP_TS_PROJECTS=app/build.json`): the tree
    scan never sees one no tsconfig references, and an owner map without it
    would identify no project for its files."""
    checkout = checkout.resolve()
    paths = _tsconfig_paths(checkout)
    for rel in extra_configs or ():
        rel = posix_path(rel)
        if rel.endswith(".json") and (checkout / rel).is_file() and rel not in paths:
            paths.append(rel)
    paths = sorted(set(paths))
    payload = run_oracle(checkout, paths)
    configs: dict[str, dict[str, Any]] = {}

    def absorb(records: list[Any]) -> None:
        for entry in records:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                configs[posix_path(entry["path"])] = _normalize_entry(entry)

    absorb(payload.get("configs") or [])
    reached = 0
    for _round in range(6):
        named = {
            target
            for entry in configs.values()
            if entry["parsed"]
            for target in [
                *(_member_config(ref, checkout) for ref in entry["projectReferences"]),
                *(
                    _member_config(_real_member(checkout, ref), checkout)
                    for ref in entry["projectReferences"]
                ),
                *entry["extendedSourceFiles"],
            ]
            if target.endswith(".json") and target not in configs and (checkout / target).is_file()
        }
        if not named:
            break
        reached += len(named)
        if reached > MAX_REACHED_CONFIGS:
            raise SystemExit(
                f"scip_ts_projects: cannot read the TypeScript projects: references and"
                f" extends chains name more than {MAX_REACHED_CONFIGS} configs past the"
                " tracked tsconfig files; links that lead back into a hub's directory name"
                " it again at each depth"
            )
        before = len(configs)
        absorb(run_oracle(checkout, sorted(named)).get("configs") or [])
        if len(configs) == before:
            break
    return _Tree(configs)


def load_or_build_tree(
    checkout: Path,
    tree_path: Path | None = None,
    extra_configs: list[str] | None = None,
) -> _Tree:
    """The pass's persisted tree, or one oracle run, persisted so the pass's
    later steps read it instead of running node again."""
    if tree_path is not None and tree_path.is_file():
        payload = json.loads(tree_path.read_text(encoding="utf-8"))
        return _Tree({entry["path"]: entry for entry in payload})
    tree = load_tree(checkout, extra_configs)
    if tree_path is not None:
        tree_path.parent.mkdir(parents=True, exist_ok=True)
        tree_path.write_text(json.dumps(list(tree.configs.values())), encoding="utf-8")
    return tree


def _normalize_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """The oracle's record with list fields typed for the callers below."""

    def names(key: str) -> list[str]:
        value = entry.get(key)
        return [posix_path(str(item)) for item in value] if isinstance(value, list) else []

    return {
        "path": posix_path(str(entry.get("path") or "")),
        "fileNames": names("fileNames"),
        "projectReferences": names("projectReferences"),
        "extendedSourceFiles": names("extendedSourceFiles"),
        "wildcardDirectories": names("wildcardDirectories"),
        "declaresFiles": bool(entry.get("declaresFiles", True)),
        "parsed": bool(entry.get("parsed", False)),
        "errors": [str(item) for item in entry.get("errors") or []],
    }


def _config_dir(rel: str) -> str:
    return posix_path(str(PurePosixPath(posix_path(rel)).parent))


def _under(directory: str, rel: str) -> bool:
    path = posix_path(rel)
    if directory in ("", "."):
        return True
    return path == directory or path.startswith(directory + "/")


def _reference_project(config: str, ref: str) -> str:
    """The project a reference of `config` names, checkout-relative: the oracle
    returns its references already resolved."""
    return posix_path(ref)


def _member_config(project: str, checkout: Path | None = None) -> str:
    """The config a member is indexed through: its own file, or the directory
    member's `tsconfig.json`.
    A member *directory* named like a config (`x.json/`) is read through its
    own `tsconfig.json` whenever the checkout says it is a directory."""
    path = posix_path(project)
    if path in (".", ""):
        return "tsconfig.json"
    if path.endswith(".json") and checkout is not None and (checkout / path).is_dir():
        return f"{path}/tsconfig.json"
    if path.endswith(".json"):
        return path
    return f"{path.rstrip('/')}/tsconfig.json"


def posix_path(path: str) -> str:
    """Normalize slashes and a `./` prefix; keep a leading hidden-directory dot.

    A bare `./` is the checkout root spelled with a prefix: it normalizes to
    `.`, the same identity `.` carries, never to the empty string."""
    path = path.replace("\\", "/")
    if path == "./":
        return "."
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
    """A suffix of `TS_SUFFIXES` in any case, as the delta window lists the file and the
    tier's watermark vouches for it (`compiler_tiers.owns_path`)."""
    return posix_path(relpath).lower().endswith(TS_SUFFIXES)


def same_name_files(paths: Iterable[str], tracked: Iterable[str]) -> list[str]:
    """The TypeScript files of `tracked` that share a directory and a name with a
    TypeScript file of `paths`, the files a window added or deleted. An `include` wildcard
    keeps one file of a name, the first of its extension's group, so deleting `view.ts`
    gives the project back `view.tsx`, and `view.d.ts` and `view.js` beside it, and adding
    it takes them out (tsc 5.9.3 `--showConfig`). A file of another group, or one the
    project still leaves out, is in the list too: its rebuild converts it again, or
    retires it as a changed file its index lacks."""
    names = {_TS_NAME.sub("", posix_path(path)) for path in paths if is_typescript_path(path)}
    return [
        path
        for path in tracked
        if is_typescript_path(path) and _TS_NAME.sub("", posix_path(path)) in names
    ]


def is_shared_change(relpath: str) -> bool:
    path = posix_path(relpath)
    name = Path(path).name
    if name in LOCKFILE_NAMES:
        return True
    if "/" in path:
        return False
    if name in ROOT_SHARED_NAMES:
        return True
    return name.startswith("tsconfig") and name.endswith(".json")


def is_project_config_change(relpath: str) -> bool:
    """A package manifest, lockfile, tsconfig or jsconfig that can change resolution."""
    name = Path(posix_path(relpath)).name
    return name in LOCKFILE_NAMES or name in ROOT_SHARED_NAMES or _config_named(relpath)


def is_index_trigger(relpath: str) -> bool:
    """A path that should select its owning member for (re)indexing."""
    return is_typescript_path(relpath) or is_project_config_change(relpath)


def _member_stop_config(project: str) -> str:
    """The config `discover` reads and stops at for a member: the explicit
    file a member named by a config is, or the directory member's own
    `tsconfig.json`."""
    path = posix_path(project)
    return path if path.endswith(".json") else f"{path.rstrip('/')}/tsconfig.json"


def is_member_config_change(relpath: str, projects: list[str]) -> bool:
    """A change that can rebuild a member: `is_project_config_change`, or an explicit
    member's own config whatever it is named (`app/build.json`), deleted cases included:
    a deleted member config is that member's own change, and the member survives
    discovery as a phantom (a reference to a missing target is still a member). A member
    *directory* named `x.json` cannot collide: its changes ride under `x.json/`, never as
    the bare path."""
    return is_project_config_change(relpath) or posix_path(relpath) in {
        _member_stop_config(project) for project in projects
    }


def _config_named(relpath: str) -> bool:
    """A tsconfig or a jsconfig, by its name."""
    name = Path(posix_path(relpath)).name
    return name.startswith(("tsconfig", "jsconfig")) and name.endswith(".json")


class ExtendedConfigs(NamedTuple):
    """The configs a project reads besides the ones `is_member_config_change` counts by
    name (`extended_configs`): their checkout-relative `names`, and whether the walk
    followed every `extends` entry. One it does not follow can name any file
    (`_unfollowed`), so a window that changes any path but a TypeScript source then
    changes a config."""

    names: frozenset[str] = frozenset()
    followed: bool = True

    def changes(self, path: str) -> bool:
        """Whether a window that changes `path` changes one of these configs."""
        path = posix_path(path)
        return path in self.names or not (self.followed or is_typescript_path(path))


# What a check without a checkout reads: no config, and every entry followed.
_NOTHING_EXTENDED = ExtendedConfigs()


def extended_configs(checkout: Path, projects: Iterable[str] = ()) -> ExtendedConfigs:
    """The checkout-relative paths of the configs a project reads besides the ones
    `is_member_config_change` counts by name (`ExtendedConfigs`): a `paths` alias in one
    moves an import as one in a tsconfig does, whatever the file is named. The walk starts
    from each tracked `tsconfig*.json` and `jsconfig*.json` and from the config of each of
    `projects` (`_indexer_config`), and follows each config's `references`
    (`_referenced_configs`) and `extends`. A config it starts from, or one a reference
    names, counts under every name it is reported by (`_reported_names`), whether the
    checkout holds it or not: TypeScript reads the file a tracked link names through it,
    the indexer indexes a project through a referenced config (`_walk_references`), and
    TypeScript reads that config to build the project that references it. A name that
    counts already, a member's own config among them, is left out, as a change to it
    selects the projects that own it, unless the references of one of `projects` reach
    it from outside that project, whose merge can keep the documents of the project it
    names (`_merge_can_keep`). The files an `extends` entry can name count up to the one
    TypeScript reads, the first that exists, through its place among them
    (`_extends_candidates`, `_extended_place`), whether the checkout holds them or not: a
    window that adds one before it, or changes or deletes it, changes the config.
    The one it reads is followed in turn, where TypeScript reads it (`_read_at`). When
    none exists, or the one read is unknown, each counts and each that exists is
    followed. A config outside the checkout, or one that cannot be read, adds nothing. An
    entry that can resolve through a bare `imports` target (`_unfollowed`) leaves the
    walk not `followed`. The walk reads each config once, then follows each project
    through the references it read (`_reached_outside`)."""
    root = checkout.resolve()
    listed = subprocess.run(
        ["git", "-C", str(checkout), "ls-files", "-z", "--"]
        + [":(glob)**/tsconfig*.json", ":(glob)**/jsconfig*.json"],
        check=True,
        capture_output=True,
    ).stdout
    tracked = [checkout / os.fsdecode(name) for name in listed.split(b"\0") if name]
    starts = {project: _indexer_config(checkout, project) for project in projects}
    members = list(starts)
    todo: list[Path] = []
    found: set[str] = set()
    seen: set[Path] = set()
    names: dict[Path, set[str]] = {}
    references: dict[Path, list[Path]] = {}
    followed = True

    def read(config: Path) -> None:
        if config not in names:
            names[config] = _reported_names(config, checkout, root)
            found.update(n for n in names[config] if not is_member_config_change(n, members))
            if os.path.isfile(config):
                todo.append(config)

    for config in [*tracked, *starts.values()]:
        read(config)
    while todo:
        config = todo.pop()
        if config in seen:
            continue
        seen.add(config)
        try:
            data = load_tsconfig(config)
        except (OSError, ValueError):
            continue
        references[config] = _referenced_configs(config, data)
        for referenced in references[config]:
            read(referenced)
        extends = data.get("extends") or []
        specs = [extends] if isinstance(extends, str) else extends
        for spec in specs if isinstance(specs, list) else []:
            if not isinstance(spec, str):
                continue
            candidates, in_place = _extends_candidates(config, spec)
            if (place := _extended_place(config, spec)) is not None:
                candidates = candidates[: place[1]]
            for path in candidates:
                found |= _reported_names(path, checkout, root)
            for manifest in _manifests_read(config, spec):
                found |= _reported_names(manifest, checkout, root)
            todo += [
                _read_at(path, linked=i >= in_place)
                for i, path in enumerate(candidates)
                if os.path.isfile(path)
            ]
            followed = followed and not _unfollowed(config, spec)
    for project, config in starts.items():
        found |= _reached_outside(project, config, names, references)
    return ExtendedConfigs(frozenset(found), followed)


def _reached_outside(
    project: str, config: Path, names: dict[Path, set[str]], references: dict[Path, list[Path]]
) -> set[str]:
    """The names of `config`, the config of `project`, and of each config its references
    reach, that lie outside `project` (`project_owns`). `names` holds each config's names,
    and `references` the configs each config's own `references` name: `extends` passes
    none on."""
    reached, todo = {config}, [config]
    while todo:
        for referenced in references.get(todo.pop(), []):
            if referenced not in reached:
                reached.add(referenced)
                todo.append(referenced)
    return {name for path in reached for name in names[path] if not project_owns(project, name)}


def _referenced_configs(config: Path, data: dict[str, Any]) -> list[Path]:
    """The configs the `references` of `config` name: the one the indexer reads for each
    (`_indexer_config`) and, where it differs, the one TypeScript reads, the path itself
    when it ends in `.json` and its `tsconfig.json` otherwise."""
    references = data.get("references")
    found: list[Path] = []
    for entry in references if isinstance(references, list) else []:
        if rel := _reference_path(entry):
            path = Path(os.path.normpath(os.path.join(config.parent, rel)))
            typescript = path if path.name.endswith(".json") else path / "tsconfig.json"
            found += [_indexer_config(config.parent, rel), typescript]
    return list(dict.fromkeys(found))


def _manifests_read(config: Path, spec: str) -> list[Path]:
    """The `package.json` files TypeScript looks for to resolve an `extends` entry that is
    no path (`_names_a_file`), as `_extends_candidates` reads the entry, whether the
    checkout holds them or not: the one in the directory `.` or `..` names; else those it
    looks for to find the package `config` lies in (`_scope_manifests`), whose `imports`,
    `name` and `exports` it reads for any such entry (`_imported`, `_own_package`), then
    under node_modules a package's own and one in the directory the entry names, `..`
    resolved by name (`_exported`, `_package_config`, `_versioned`). Creating or deleting
    one, or editing its `imports`, `name`, `exports`, `tsconfig` or `typesVersions`
    field, moves the config the entry names."""
    spec = spec.replace("\\", "/")
    if _names_a_file(spec):
        return []
    if spec in (".", ".."):
        return [Path(os.path.normpath(config.parent / spec / "package.json"))]
    found = _scope_manifests(config)
    if ":" not in spec:
        name, _ = _package_name(spec)
        parents = (config.parent, *config.parent.parents)
        found += [p / "node_modules" / d / "package.json" for p in parents for d in (name, spec)]
    return list(dict.fromkeys(Path(os.path.normpath(manifest)) for manifest in found))


def _reported_names(path: Path, checkout: Path, root: Path) -> set[str]:
    """The `root`-relative names git can report a change of the config at `path` under
    (`path` lexical, under `checkout`): its own, each symlink its resolution passes (a
    directory's on the way, its own, one a link names), the path each link names, and the
    file it resolves to. The resolution walks a name at a time, as the kernel does: a `..`
    in a link's target leaves the directory the names before it resolve to, so a link
    those pass counts. A commit that only retargets a link changes the link's name alone;
    one that deletes a link or a directory on the way changes the name of the first one
    the target lacks. A path under the checkout's real path (`root`), as a config found
    under node_modules is read at its real path (`_read_at`), walks from there. Names
    outside the checkout add nothing."""
    rest: list[str] = []
    for base in (Path(os.path.abspath(checkout)), root):
        with contextlib.suppress(ValueError):
            rest = list(Path(os.path.abspath(path)).relative_to(base).parts)
            break
    names: set[str] = set()

    def count(name: Path) -> None:
        if name.is_relative_to(root) and name != root:
            names.add(name.relative_to(root).as_posix())

    at, hops = root, 0  # `at` holds no link: the names walked so far resolved
    count(root.joinpath(*rest))
    while rest:
        name = rest.pop(0)
        if name == "..":
            at = at.parent
            continue
        step = at / name
        if os.path.islink(step):
            count(step)
            hops += 1
            if hops > 40:  # the links the kernel follows before ELOOP
                break
            target = Path(os.readlink(step))
            at = Path(target.anchor) if target.is_absolute() else at
            rest = [*target.relative_to(target.anchor).parts, *rest]
            count(Path(os.path.normpath(at.joinpath(*rest))))
            continue
        if not os.path.exists(step):
            count(step)  # deleted, or never there
            break
        at = step
    # Not `Path.resolve`: before Python 3.13 it raises on a link loop, a name TypeScript
    # passes over for the next (`_extended_place`). A NUL in the name, which no file
    # holds, raises here too.
    with contextlib.suppress(ValueError):
        if (resolved := Path(os.path.realpath(path))).is_relative_to(root):
            names.add(resolved.relative_to(root).as_posix())
    return names


def _prefix(name: str) -> str:
    """What each root-relative path below the root-relative directory `name` begins with:
    `name/`, and nothing for the root itself, `.`, which holds every path, though git
    reports none with a leading `./`."""
    return "" if name == "." else f"{name}/"


def _reference_path(entry: object) -> str | None:
    """The path a `references` entry names, a backslash in it a `/`, as TypeScript reads
    it."""
    if isinstance(entry, dict):
        entry = entry.get("path")
    return entry.replace("\\", "/") if isinstance(entry, str) else None


def _extends_candidates(
    config: Path, spec: str, *, ranged: bool = True, memo: _ParentReads | None = None
) -> tuple[list[Path], int]:
    """The files an `extends` entry can name, in the order TypeScript tries them, and how
    many of them, from the first, it reads where it finds them; it reads the first that
    exists. A backslash in the entry is a `/`.

    1. A path (`_names_a_file`): the path, then with `.json` added unless it has that
       ending.
    2. `.` or `..`: the directory, read as a package's (`_in_directory`).
    3. A package name: the files the `imports` of the package `config` lies in map an
       entry that starts with `#` to (`_imported`), then the files that package's
       `exports` map the entry to, when it starts with its name (`_own_package`), in two
       passes: the `.json` file beside each `.js`, `.ts` or `.d.ts` target, then every
       target (`_exported`); then, unless the entry holds a `:`, which TypeScript takes
       for a URL, in each node_modules up the tree, the files the package's `exports` map
       its subpath to when it has them (`_exported`; without `ranged`, none under a
       `types@` key), else the path, with the package's `tsconfig` field and
       `typesVersions` (`_unexported`). TypeScript reads one it finds under node_modules
       at its real path (`_read_at`).

    A bare `imports` target, which TypeScript resolves as a module, is not followed
    (`_unfollowed`). `memo` keeps the files each node_modules directory gives an entry,
    for every config of one check that reads them."""
    spec = spec.replace("\\", "/")
    if _names_a_file(spec):
        path = Path(os.path.normpath(os.path.join(config.parent, spec)))
        files = [path] if spec.endswith(".json") else [path, Path(f"{path}.json")]
        return files, len(files)
    if spec in (".", ".."):
        directory = Path(os.path.normpath(config.parent / spec))
        files = _in_directory(directory, _manifest(directory), ranged, True)
        return files, len(files)
    candidates, _ = _imported(config, spec, ranged)
    if own := _own_package(config, spec):
        exports = _manifest(own[0]).get("exports")
        if exports not in (None, False, ""):
            # TypeScript resolves a self-reference twice, by the TypeScript and declaration
            # extensions first, which a config lookup asks for none of, yet that pass reads
            # the `.json` file beside a `.js`, `.ts` or `.d.ts` target
            # (`loadModuleFromSelfNameReference`, `tryAddingExtensions`).
            candidates += _exported(*own, exports, ranged, json_targets=False)
            candidates += _exported(*own, exports, ranged)
    in_place = len(candidates)
    if ":" in spec:
        return candidates, in_place
    for parent in (config.parent, *config.parent.parents):
        if memo is None or (found := memo.get((parent, spec, ranged))) is None:
            found = _in_node_modules(parent, spec, ranged)
            if memo is not None:
                memo[(parent, spec, ranged)] = found
        candidates += found
    return candidates, in_place


# the files the node_modules of each directory gives each `extends` entry
# (`_in_node_modules`), by directory, entry and whether a range counts
_ParentReads = dict[tuple[Path, str, bool], list[Path]]


def _in_node_modules(parent: Path, spec: str, ranged: bool) -> list[Path]:
    """The files TypeScript tries for the `extends` entry `spec`, a package name, in the
    node_modules of `parent` (`_extends_candidates`)."""
    name, subpath = _package_name(spec)
    package = parent / "node_modules" / name
    manifest = _manifest(package)
    exports = manifest.get("exports")
    if exports not in (None, False, ""):  # TypeScript resolves through it alone
        return _exported(package, subpath, exports, ranged)
    return _unexported(package, subpath, manifest, ranged, folder=spec.endswith("/"))


def _names_a_file(spec: str) -> bool:
    """Whether TypeScript reads an `extends` entry as the path of a file: a rooted one, or
    one that starts with `./` or `../`. Any other is a module name, a directory for `.`
    and `..`, else a package, a leading dot or not."""
    return os.path.isabs(spec) or spec.startswith(("./", "../"))


def _own_package(config: Path, spec: str) -> tuple[Path, str] | None:
    """The directory of the package `config` lies in, the one of its nearest
    `package.json`, and the subpath of `spec` in it, when `spec` starts with that
    package's `name`, which TypeScript resolves through the package's own `exports`
    before it looks under node_modules (`loadModuleFromSelfNameReference`). None
    otherwise."""
    scope = _scope(config)
    name = _manifest(scope).get("name") if scope else None
    if scope is None or not isinstance(name, str):
        return None
    # TypeScript compares their segments (`getPathComponents`), which drops a last empty one
    parts, own = (s.removesuffix("/").split("/") if s else [] for s in (spec, name))
    return (scope, "/".join(parts[len(own) :])) if parts[: len(own)] == own else None


def _scope(config: Path) -> Path | None:
    """The directory of the package `config` lies in, the one of its nearest
    `package.json` (`_scope_manifests`)."""
    manifest = _scope_manifests(config)[-1]
    return manifest.parent if os.path.isfile(manifest) else None


def _scope_manifests(config: Path) -> list[Path]:
    """The `package.json` files TypeScript looks for to find the package `config` lies in
    (`getPackageScopeForPath`), in its order: one in each directory from that of `config`
    up, to the first that exists, or to the root when none does. Creating one before that
    one, or deleting it, moves the package."""
    found: list[Path] = []
    for directory in config.parents:
        found.append(directory / "package.json")
        if os.path.isfile(found[-1]):
            break
    return found


def _imported(config: Path, spec: str, ranged: bool) -> tuple[list[Path], list[str]]:
    """The configs the `imports` of the package `config` lies in (`_scope`) map an entry
    that starts with `#` to (`_looked_up`), and the bare targets it maps the entry to,
    which TypeScript resolves as a module from that package's directory and the walk does
    not follow: those that start with no `./` and that TypeScript does not reject
    (`_NO_MODULE`). None for `#` and an entry that starts with `#/`, and none when the
    package's `imports` is no object. When none of them resolves, TypeScript goes on to
    the package's own `exports` and to node_modules."""
    if not spec.startswith("#") or spec == "#" or spec.startswith("#/"):
        return [], []
    scope = _scope(config)
    imports = _manifest(scope).get("imports") if scope is not None else None
    if scope is None or not isinstance(imports, dict):
        return [], []
    configs, others = _looked_up(scope, spec, imports, ranged)
    return configs, [t for t in others if not _NO_MODULE.match(t)]


def _unfollowed(config: Path, spec: str) -> list[str]:
    """The bare `imports` targets an `extends` entry maps to under any condition
    (`_imported`). TypeScript resolves one as a module, to a file the walk does not
    follow; one counts even after a target that exists, which TypeScript reads first."""
    return _imported(config, spec.replace("\\", "/"), ranged=True)[1]


def _unexported(
    package: Path, subpath: str, manifest: dict[str, Any], ranged: bool, *, folder: bool
) -> list[Path]:
    """The configs TypeScript tries for an `extends` entry of a package whose `exports`
    is missing, null, false or empty, in its order: the files the package's `typesVersions`
    maps the subpath to (`_versioned`), then the path, `..` resolved by name as TypeScript
    does, as a file (`_as_file`), or the file `.json` in it for an entry that ends in `/`
    (`folder`), whose separator TypeScript keeps, then the directory the path names, with
    the `tsconfig` field of its own `package.json` (`_in_directory`). A subpath reads a
    `package.json` of its own, instead of the package's and with no subpath mapped, only
    when the package's manifest holds no `exports` field at all. A `typesVersions` key
    that matches ends the list."""
    base = Path(os.path.normpath(package / subpath)) if subpath else package
    own = not subpath or ("exports" not in manifest and os.path.isfile(base / "package.json"))
    candidates: list[Path] = []
    if not own:
        mapped, final = _versioned(package, subpath, manifest, ranged, root=manifest)
        if final:
            return mapped
        candidates += mapped
    candidates += [base / ".json"] if folder else _as_file(base)
    return candidates + _in_directory(base, _manifest(base) if own else manifest, ranged, own)


def _in_directory(
    directory: Path, manifest: dict[str, Any], ranged: bool, field: bool
) -> list[Path]:
    """The configs TypeScript tries in `directory` as a directory, in its order: the files
    the `typesVersions` of `manifest` maps the path the `tsconfig` field of the
    directory's `package.json` names to (with `field`; `""` when it names the directory),
    else `tsconfig`, when that path lies in the directory (`_versioned`), then the files
    TypeScript tries for that path (`_package_config`), then the directory's
    tsconfig.json. A `typesVersions` key that matches ends the list."""
    config = _package_config(directory) if field else None
    index, files = config or (directory / "tsconfig", [])
    found: list[Path] = []
    if index.is_relative_to(directory):
        module = "" if index == directory else index.relative_to(directory).as_posix()
        mapped, final = _versioned(directory, module, manifest, ranged)
        if final:
            return mapped
        found += mapped
    return [*found, *files, directory / "tsconfig.json"]


def _versioned(
    directory: Path,
    module: str,
    manifest: dict[str, Any],
    ranged: bool,
    *,
    root: dict[str, Any] | None = None,
) -> tuple[list[Path], bool]:
    """The configs the `typesVersions` of `manifest` maps `module` to in `directory`, in the
    order TypeScript tries them (`_substituted`, which applies `root` in a target's
    directory), and whether they are all it tries. TypeScript takes the map of the first
    version range that holds its own version, reads the path itself when no key of that
    map matches `module` (`_mapped`), and fails a lookup that finds none of a matched
    key's targets. Only `*` holds every version, and the harness does not test the
    others: a range before `*` may hold TypeScript's version, so with `ranged` the targets
    of every map up to `*` count and none ends the lookup, and without it the first range
    maps nothing."""
    versions = manifest.get("typesVersions")
    found: list[Path] = []
    for i, key in enumerate(_in_js_order(versions) if isinstance(versions, dict) else ()):
        if key != "*" and not ranged:
            return found, False
        paths = versions[key]
        targets = _mapped(paths, module) if isinstance(paths, dict) else None
        for pattern, target in targets or []:
            found += _substituted(directory, pattern, target, root, ranged)
        if key == "*":
            return found, i == 0 and targets is not None
    return found, False


def _as_file(path: Path) -> list[Path]:
    """The files TypeScript's config lookup tries for `path` as a file (`loadModuleFromFile`):
    the path itself when it ends in `.json`, the `.json` file beside one ending in `.js`,
    `.ts` or `.d.ts` (`_CONFIG_BESIDE`), and the path with `.json` added, `/.json` for the
    root; never a path with no such ending as it is."""
    files = [path] if path.name.endswith(".json") else []
    if ending := next((e for e in _CONFIG_BESIDE if path.name.endswith(e)), ""):
        files.append(path.with_name(path.name.removesuffix(ending) + ".json"))
    return [*files, Path(f"{path}.json")]


def _in_js_order(keys: Iterable[str]) -> list[str]:
    """`keys` in the order JavaScript visits an object's own keys: those that name an
    array index (a decimal with no leading zero below 2**32 - 1) ascending, then the others
    as written."""
    keys = list(keys)
    index = [k for k in keys if k.isdecimal() and str(int(k)) == k and int(k) < 2**32 - 1]
    return sorted(index, key=int) + [k for k in keys if k not in index]


def _mapped(paths: dict[str, Any], module: str) -> list[tuple[str, str]] | None:
    """The targets of the `typesVersions` key TypeScript matches `module` to
    (`matchPatternOrExact`), each as written and with its star filled in with the part of
    `module` the key's star stands for, left as written when that part is empty, as
    TypeScript's `matchedStar ?` does: a key without a star that is `module`, else the
    first of the patterns of one star whose part before it is longest. None when no key
    matches, and when the key `""` matches, which TypeScript reads as no match."""
    star = ""
    if "*" not in module and module in paths:
        if not module:
            return None
        key = module
    else:
        fitting = [
            k
            for k in paths
            if k.count("*") == 1
            and len(module) >= len(k) - 1
            and module.startswith(k.partition("*")[0])
            and module.endswith(k.partition("*")[2])
        ]
        if not fitting:
            return None
        key = max(fitting, key=lambda k: k.index("*"))
        head, _, tail = key.partition("*")
        star = module[len(head) : len(module) - len(tail)]
    targets = paths[key] if isinstance(paths[key], list) else []
    return [(t, t.replace("*", star, 1) if star else t) for t in targets if isinstance(t, str)]


def _substituted(
    directory: Path, pattern: str, target: str, root: dict[str, Any] | None, ranged: bool
) -> list[Path]:
    """The files TypeScript tries for one `typesVersions` target in `directory`, `pattern`
    as the map writes it and `target` with its star filled in: the target itself when the
    pattern ends in a file extension (`_EXTENSIONS`), then the rest by the map's loader.
    A directory's map reads a target as a `tsconfig` field: as a file (`_as_file`) unless
    it ends in `/` or names the root, then its tsconfig.json. A subpath's map, whose
    manifest is `root`, reads a target ending in `/` as the file `.json` in it, and any
    other, the root included, as a file (`_as_file`), then the directory it names with the
    map of `root` (`_in_directory`), and the `tsconfig` field of `root` only in the
    package's own directory, which a target ending in `/` never names, as TypeScript keeps
    the separator. A backslash in `target` is a `/`, as TypeScript joins it to a path."""
    target = target.replace("\\", "/")
    path = Path(os.path.normpath(directory / target))
    files = [path] if pattern.endswith(_EXTENSIONS) else []
    folder = target.endswith("/")
    if root is None:
        as_file = [] if folder or path == path.parent else _as_file(path)
        return [*files, *as_file, path / "tsconfig.json"]
    files += [path / ".json"] if folder else _as_file(path)
    return files + _in_directory(path, root, ranged, path == directory and not folder)


def _package_name(spec: str) -> tuple[str, str]:
    """The package a bare `extends` entry names and the subpath in it: `@org/config/base`
    is `@org/config` and `base`."""
    parts = spec.split("/")
    split = 2 if spec.startswith("@") else 1
    return "/".join(parts[:split]), "/".join(parts[split:])


def _manifest(package: Path) -> dict[str, Any]:
    """The `package.json` in `package`, read as TypeScript reads a config
    (`load_tsconfig`), {} when it is missing, unreadable or not an object."""
    try:
        return load_tsconfig(package / "package.json")
    except (OSError, ValueError):
        return {}


def _exported(
    package: Path, subpath: str, exports: object, ranged: bool, *, json_targets: bool = True
) -> list[Path]:
    """The configs the `exports` of the package in `package` maps `subpath` to
    (`_looked_up`, with `json_targets`), by the key `./` and the subpath, or `.` for none;
    a target, or the conditions of the package's root, stands for an object that maps `.`
    to it."""
    key = f"./{subpath}" if subpath else "."
    if not isinstance(exports, dict) or not any(str(k).startswith(".") for k in exports):
        exports = {".": exports}
    return _looked_up(package, key, exports, ranged, json_targets=json_targets)[0]


def _looked_up(
    package: Path, key: str, table: dict[str, Any], ranged: bool, *, json_targets: bool = True
) -> tuple[list[Path], list[str]]:
    """The configs the `exports` or `imports` object `table` of the package in `package`
    maps `key` to, in the order TypeScript tries them (`_targets`): a JSON target itself,
    and the `.json` file beside a `.js`, `.ts` or `.d.ts` one (`_CONFIG_BESIDE`), once the
    star of a pattern, or the end of a folder key's target (one ending in `/`), stands for
    the rest of the key; a target of another kind names none, nor does one TypeScript
    rejects, with a segment of `_UNEXPORTABLE` after its `./` or in the part of the key it
    is filled with. A key that is `key` wins, even one that maps it to null, which names
    none; then the pattern or folder key with the longest part before the star, or the
    longest folder key, a pattern before a folder key of that length (`_key_order`).
    Then the targets that start with no `./`, as written, which only an `imports` field
    can resolve (`_imported`). Without `json_targets`, as in the first pass of a lookup
    through the package's own `exports` (`_extends_candidates`), a JSON target names
    none."""
    exact = key in table and "*" not in key and not key.endswith("/")
    entry, star, rest = table.get(key) if exact else None, None, ""
    expanding = sorted(
        (str(k) for k in table if str(k).count("*") == 1 or str(k).endswith("/")),
        key=_key_order,
    )
    for pattern in [] if exact else expanding:
        head, asterisk, tail = pattern.partition("*")
        if not asterisk and key.startswith(head):  # a folder key: its target, then the rest
            entry, rest = table[pattern], key[len(head) :]
            break
        fits = key.startswith(head) and key.endswith(tail) and len(key) >= len(head) + len(tail)
        if asterisk and fits:
            entry, star = table[pattern], key[len(head) : len(key) - len(tail)]
            break
    filled = (rest if star is None else star).split("/")
    configs, others = [], []
    for written in _targets(entry, ranged):
        target = written.replace("\\", "/")  # as TypeScript joins it to the package's path
        if rest and not target.endswith("/"):
            continue
        if not written.startswith("./"):
            others.append(written)
            continue
        if _UNEXPORTABLE.intersection([*target.split("/")[1:], *filled]):
            continue
        target = target + rest if star is None else target.replace("*", star)
        if json_targets and target.endswith(".json"):
            configs.append(target)
        elif ending := next((e for e in _CONFIG_BESIDE if target.endswith(e)), ""):
            configs.append(target.removesuffix(ending) + ".json")
    return [Path(os.path.normpath(package / c)) for c in configs], others


def _key_order(key: str) -> tuple[int, bool, int]:
    """TypeScript's order of the `exports` or `imports` keys that expand
    (`comparePatternKeys`): the longer part before the star, or the longer folder key,
    first; a pattern before a folder key of that length; then the longer key."""
    star = key.find("*")
    return (-(len(key) if star == -1 else star + 1), star == -1, -len(key))


def _targets(entry: object, ranged: bool) -> list[str]:
    """The targets an `exports` or `imports` entry holds, in the order TypeScript tries
    them, the next when one does not resolve: through its lists, and the conditions a
    config lookup resolves under (`_CONFIG_CONDITIONS`), in their order; with `ranged`, a
    `types@` key too."""
    if isinstance(entry, str):
        return [entry]
    if isinstance(entry, list):
        return [t for e in entry for t in _targets(e, ranged)]
    if isinstance(entry, dict):
        return [
            t
            for key, e in entry.items()
            if key in _CONFIG_CONDITIONS or (ranged and key.startswith("types@"))
            for t in _targets(e, ranged)
        ]
    return []


def _package_config(package: Path) -> tuple[Path, list[Path]] | None:
    """The path the `tsconfig` field of the `package.json` in `package` names, and the
    files TypeScript tries for it, in its order: the path as a file (`_as_file`), unless
    the field ends in `/` or names the root, then the tsconfig.json in it. None when the
    manifest holds no such field or cannot be read."""
    field = _manifest(package).get("tsconfig")
    if not isinstance(field, str) or not field:
        return None
    field = field.replace("\\", "/")
    path = Path(os.path.normpath(package / field))
    as_file = [] if field.endswith("/") or path == path.parent else _as_file(path)
    return path, [*as_file, path / "tsconfig.json"]


def _extended_place(
    config: Path, spec: str, memo: _ParentReads | None = None
) -> tuple[Path, int] | None:
    """The file an `extends` entry names, found as TypeScript finds a relative path or a
    config under node_modules, and how many of the entry's candidates
    (`_extends_candidates`) count for it: those through the place of the first that
    exists without a range. None otherwise, and when a config that a range of TypeScript
    versions picks, which this does not test, would come first: one an `exports` key for
    the range names (`types@`), or one a `typesVersions` range before `*` maps the entry
    to, or the path itself, which such a range that maps nothing reads. A range's target
    can be that file too, ahead of a range that names another between them (`types@>=6.0`
    and `default` the one, `types@>=5.0` the other): the candidates without a range are
    placed among all of them as late as they fit, so the one read is the fallback's own,
    and every file before it that exists, other than it, could come first."""
    candidates, _ = _extends_candidates(config, spec, memo=memo)
    unranged, _ = _extends_candidates(config, spec, ranged=False, memo=memo)
    places: list[int] = []
    at = len(candidates)
    for path in reversed(unranged):
        at = next((i for i in range(at - 1, -1, -1) if candidates[i] == path), -1)
        if at < 0:
            return None
        places.append(at)
    # Not `Path.is_file`, which raises on a stat error such as ENAMETOOLONG: TypeScript
    # reads any as no file.
    pairs = zip(unranged, reversed(places), strict=True)
    found = next(((path, at) for path, at in pairs if os.path.isfile(path)), None)
    if found is None:
        return None
    path, at = found
    if any(other != path and os.path.isfile(other) for other in candidates[:at]):
        return None
    return path, at + 1


def _read_at(path: Path, *, linked: bool) -> Path:
    """Where TypeScript reads the config it found at `path` for an `extends` entry, and
    resolves that config's own entries from: its real path when it found it under
    node_modules (`linked`), as it resolves an external library through its links, else
    `path`, one its own package's `exports` map the entry to included."""
    return Path(os.path.realpath(path)) if linked else path


def _config_project_name(rel: str) -> str:
    """The project identity a config path names: a directory tsconfig.json is
    that directory (the checkout root tsconfig.json is '.'), an explicit config
    is its own path."""
    path = posix_path(rel)
    if path == "tsconfig.json":
        return "."
    if path.endswith("/tsconfig.json"):
        return path[: -len("/tsconfig.json")]
    return path


def project_identity(project: str, checkout: Path | None = None) -> str:
    """The canonical project name used by the ownership map."""
    return _config_project_name(_member_config(project, checkout))


def _extended_config_paths(tree: _Tree) -> set[str]:
    if tree._extended_cache is None:
        out: set[str] = set()
        for entry in tree.configs.values():
            if entry["parsed"]:
                out.update(posix_path(path) for path in entry["extendedSourceFiles"])
        tree._extended_cache = out
    return tree._extended_cache


def _referenced_config_paths(tree: _Tree) -> set[str]:
    """Configs named as projectReferences by another config: a config that is
    both extended and referenced is a project, not a shared base."""
    if tree._referenced_cache is None:
        out: set[str] = set()
        for entry in tree.configs.values():
            if not entry["parsed"]:
                continue
            for ref in entry["projectReferences"]:
                out.add(_member_config(ref))
        tree._referenced_cache = out
    return tree._referenced_cache


def _is_base_config(tree: _Tree, rel: str, extended: set[str] | None = None) -> bool:
    """A shared base config another config extends: not a project of its own.
    The checkout root tsconfig stays a project (the root residual member), and
    a config another config references as a project stays a project too."""
    ext = extended if extended is not None else _extended_config_paths(tree)
    path = posix_path(rel)
    if path in _referenced_config_paths(tree):
        return False
    return path in ext and path != "tsconfig.json"


def _canonical_in(base: str, rel: str) -> str | None:
    target = os.path.realpath(os.path.join(base, rel))
    if target == base:
        return "."
    if target.startswith(base + os.sep):
        return posix_path(os.path.relpath(target, base))
    return None


def _ownership_pool(
    tree: _Tree, checkout: Path | None, members: list[str] | tuple[str, ...]
) -> dict[str, str]:
    """The owner candidate set: the selected/known member identities plus the
    project identities of every config path reachable by a cycle-safe
    transitive walk over projectReferences starting at each member's config.
    Extension-only shared bases and unreferenced configs never enter."""
    names: dict[str, str] = {}
    for project in members:
        ident = project_identity(project, checkout)
        names.setdefault(ident, _member_config(project, checkout))
        for config in _closure_configs(tree, project, checkout):
            names.setdefault(_config_project_name(config), config)
    return names


def _owners_for_pool(tree: _Tree, checkout: Path | None, names: dict[str, str]) -> dict[str, str]:
    cache_key = (str(checkout) if checkout is not None else "", tuple(sorted(names)))
    cached = tree._ownership_cache.get(cache_key)
    if cached is not None:
        return cached
    holders: dict[str, list[str]] = {}
    errored = _errored(tree, names)
    for name, config in names.items():
        entry = tree.entry(config)
        if entry is None or not entry["parsed"]:
            continue
        seen: set[str] = set()
        for rel in entry["fileNames"]:
            if rel in seen:
                continue
            seen.add(rel)
            holders.setdefault(rel, []).append(name)
    canonical: dict[str, str] = {}
    groups: dict[str, list[tuple[str, str]]] = {}
    base = os.path.realpath(str(checkout)) if checkout is not None else None
    for rel, candidates in holders.items():
        key = canonical.get(rel)
        if key is None:
            key = (_canonical_in(base, rel) if base is not None else None) or rel
            canonical[rel] = key
        for name in candidates:
            groups.setdefault(key, []).append((rel, name))
    owners: dict[str, str] = {}
    for key, entries in groups.items():
        order = list(dict.fromkeys(name for _rel, name in entries))
        chosen = min(order, key=lambda name: _owner_rank(name, key, name in errored))
        for rel, _name in entries:
            owners[rel] = chosen
        owners.setdefault(key, chosen)
    tree._ownership_cache[cache_key] = owners
    return owners


def _errored(tree: _Tree, names: dict[str, str]) -> set[str]:
    """The projects of `names`, each with its config, whose parsed config holds a
    diagnostic, which scip-typescript refuses (`_owner_rank`)."""
    return {
        name
        for name, config in names.items()
        if (entry := tree.entry(config)) is not None and entry["parsed"] and entry["errors"]
    }


def _owner_rank(name: str, path: str, errored: bool) -> tuple[bool, bool, int, str]:
    """Where the project `name` stands among the holders of `path` (`_owners_for_pool`),
    the least first. scip-typescript refuses a config with any non-18003 diagnostic and
    indexes nothing, so a clean holder owns the file before an `errored` one; then one
    whose directory holds the file, then by `_holder_order`."""
    specificity, spelled = _holder_order(name)
    return (errored, not project_owns(name, path), specificity, spelled)


def _holder_order(name: str) -> tuple[int, str]:
    """The order of holders that `_owner_rank` falls back on, the least first: the most
    specific project, then the first by name."""
    return (-scope_specificity(name), posix_path(name))


def ownership_of(
    tree: _Tree, checkout: Path | None = None, extra_projects: list[str] | tuple[str, ...] = ()
) -> dict[str, str]:
    """`owner(file)`: the emitting project chosen deterministically among the
    candidate projects whose parsed fileNames hold the file, preferring an
    error-free holder (a config with a non-TS18003 diagnostic indexes nothing),
    then the most specific in-scope member. Candidates are exactly the member
    set plus its transitive projectReferences closure (`_ownership_pool`). Files that
    resolve to one physical path through symlinks form one ownership group; the
    chosen owner is recorded under every spelling and the canonical path."""
    return _owners_for_pool(tree, checkout, _ownership_pool(tree, checkout, extra_projects))


def _scope_beneath(scope: str, other: str) -> bool:
    """Whether `other`'s scope is strictly below `scope`; the root scope owns
    everything beneath it."""
    other_scope = project_scope(other)
    if other_scope in ("", ".") or other_scope == scope:
        return False
    return _under(scope, other_scope)


def _is_root_member(target: str) -> bool:
    """The member named by the checkout root: the root's own files."""
    return posix_path(target).rstrip("/") in (".", "")


def _residual_files(
    tree: _Tree, checkout: Path, known: list[str], member: str
) -> tuple[str, ...] | None:
    """The files a covered umbrella member keeps for itself: the files its
    parsed fileNames hold that owner(file) assigns to it. None when the member
    has no child members (and is not the checkout root), or when nothing is left
    for a non-root member."""
    entry = tree.entry(_checkout_rel(checkout, _indexer_config(checkout, member)))
    if entry is None or not entry["parsed"] or not entry["fileNames"]:
        return None
    scope = project_scope(member)
    others = [other for other in known if other != member and _scope_beneath(scope, other)]
    if not others and not _is_root_member(member):
        return None
    owners = ownership_of(tree, checkout, known)
    ident = project_identity(member, checkout)
    other_ids = {project_identity(other, checkout) for other in others}
    seen_any = False
    for name in entry["fileNames"]:
        owner = owners.get(name)
        if owner is not None and owner != ident and owner in other_ids:
            seen_any = True
            break
    if not seen_any:
        return None  # no child compiles any of its files: a regular project
    seen: set[str] = set()
    residual: list[str] = []
    for name in entry["fileNames"]:
        if name in seen:
            continue
        seen.add(name)
        if owners.get(name) == ident:
            residual.append(name)
    if not residual and not _is_root_member(member):
        return None
    return tuple(residual)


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


def _is_workspace(root: Path) -> bool:
    if (root / "pnpm-workspace.yaml").is_file():
        return True
    try:
        pkg = json.loads((root / "package.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(pkg, dict) and isinstance(pkg.get("workspaces"), (list, dict, str))


def _workspace_package_dirs(root: Path) -> list[str]:
    if not _is_workspace(root):
        return []
    dirs = set()
    for _name, directory, _data in _rewrite().workspace_packages(root):
        if (directory / "tsconfig.json").is_file():
            dirs.add(posix_path(str(directory.relative_to(root))) or ".")
    dirs.discard(".")
    return sorted(dirs, key=lambda d: (d.count("/"), d))


class _Discovery:
    """One umbrella expansion: the members found and the configs expanded
    through, keyed by resolved config path (two configs in one directory are
    two projects)."""

    def __init__(self, checkout: Path, tree: _Tree) -> None:
        self.checkout = checkout
        self.tree = tree
        self.members: list[str] = []
        self.expanded: set[str] = set()
        self._configs: set[str] = set()

    def add(self, project: str, scope_dedupe: bool = False) -> None:
        if project in ("",) or project in self.members:
            return
        config = _member_config(project, self.checkout)
        if config in self._configs:
            return
        if scope_dedupe:
            scope = project_scope(project)
            if any(project_scope(member) == scope for member in self.members):
                return
        self._configs.add(config)
        self.members.append(project)

    def adopt(self, members: list[str]) -> list[str]:
        self.members = list(members)
        self._configs = {_member_config(member, self.checkout) for member in members}
        return self.members


def _member_file_names(tree: _Tree, checkout: Path | None, member: str) -> set[str] | None:
    """The parsed file set of the config a member names; None when unknown."""
    entry = tree.entry(_member_config(member, checkout))
    if entry is None or not entry["parsed"] or not entry["fileNames"]:
        return None
    return set(entry["fileNames"])


def _is_solution_entry(entry: dict[str, Any]) -> bool:
    """A config the compiler loads with references and no files of its own,
    read from the fields `extends` never rewrites. Diagnostics are advisory."""
    return bool(entry["projectReferences"]) and not entry["declaresFiles"]


def _covered_umbrella(disc: _Discovery, entry: dict[str, Any], seen: set[str]) -> list[str] | None:
    """The members beneath an ancestor whose parsed files reach them; None
    when the ancestor is a regular project. A member is a parsed config under
    the ancestor's directory whose parsed file set intersects the ancestor's,
    or a solution-style config beneath it expanding to reached members. A
    file no member's parsed file set owns stays residual."""
    if not entry["parsed"] or not entry["fileNames"]:
        return None
    tree = disc.tree
    checkout = disc.checkout
    extended = _extended_config_paths(tree)
    scope = _config_dir(entry["path"])
    entry_files = set(entry["fileNames"])
    deeper = sorted(
        (
            other
            for other in tree.configs.values()
            if other["path"] != entry["path"]
            and _under(scope, other["path"])
            and _config_dir(other["path"]) != scope
            and not _is_base_config(tree, other["path"], extended)
        ),
        key=lambda other: (other["path"].count("/"), other["path"]),
    )
    members: list[str] = []

    def reached(other: dict[str, Any]) -> bool:
        return bool(entry_files & set(other["fileNames"]))

    def reference_reached(other: dict[str, Any], ref: str) -> bool:
        project = _reference_project(other["path"], ref)
        names = _member_file_names(tree, checkout, project)
        return names is not None and bool(names & entry_files)

    for other in deeper:
        if other["path"] in seen or not other["parsed"]:
            continue
        if _is_solution_entry(other):
            if not any(
                _under(_config_dir(other["path"]), _reference_project(other["path"], ref))
                and reference_reached(other, ref)
                for ref in other["projectReferences"]
            ):
                continue
            disc.expanded.add(other["path"])
            nested = _Discovery(checkout, tree)
            nested.adopt(members)
            _expand_references(nested, other["path"], seen)
            members = nested.adopt(nested.members)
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
    entry_id = _config_project_name(entry["path"])
    names = _ownership_pool(tree, checkout, members)
    names.setdefault(entry_id, entry["path"])
    owners = _owners_for_pool(tree, checkout, names)
    member_ids = {project_identity(member, checkout) for member in members}
    if owners is None or not any(
        owners.get(name) in member_ids and owners.get(name) != entry_id for name in entry_files
    ):
        return None  # nothing beneath owns any of the ancestor's files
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
        if member is not None and member["parsed"]:
            covered = _covered_umbrella(disc, member, seen)
            if covered:
                disc.expanded.add(member_config)
                for member_path in covered:
                    disc.add(member_path)
                owners = ownership_of(disc.tree, disc.checkout, [project, *covered])
                project_id = project_identity(project, disc.checkout)
                parent_added = False
                if any(owners.get(name) == project_id for name in member["fileNames"]):
                    before = len(disc.members)
                    disc.add(project)
                    parent_added = len(disc.members) > before
                if not parent_added:
                    # With no residual member of its own, nothing would walk
                    # this covered umbrella's references in the plan.
                    _expand_references(disc, member_config, seen)
                continue
        real = _real_member(disc.checkout, project)
        if real != project:
            held = disc.tree.entry(_member_config(real))
            if held is not None and _is_solution_entry(held):
                continue  # a hub reached again through a link, expanded where it is read
            if held is None and (disc.checkout / _member_config(real)).exists():
                real = project  # unread at its real path: the tree holds it by this name
        disc.add(real)


def _real_member(checkout: Path, project: str) -> str:
    """A leaf member by the directory git tracks its files under: a reference that passes
    a directory link names the directory the link leads to, and an explicit config keeps
    its own name there, as tsc builds the files beside the name it reached a linked file
    by. A path the links lead out of the checkout, or to its root, keeps its name."""
    path = posix_path(project)
    parent, name = os.path.split(path) if path.endswith(".json") else (path, "")
    if name and (checkout / path).is_dir():
        parent, name = path, ""
    try:
        rel = Path(os.path.realpath(checkout / parent)).relative_to(checkout)
    except ValueError:
        return project
    real = posix_path(str(rel / name)) if name else posix_path(str(rel))
    return project if real in ("", ".") else real


def discover_umbrella_projects(
    checkout: Path,
    tsconfig: Path | None = None,
    expanded: set[str] | None = None,
    tree_path: Path | None = None,
) -> list[str]:
    """Member project directories or explicit tsconfig files of an umbrella
    root — its references, or the member configs covering its include — plus
    the root's own residual files as one more member; an empty list when the
    root is a regular project. `expanded` collects each config discovery read
    and expanded through, so a change to one keeps the full set (`umbrella_configs`)."""
    checkout = checkout.resolve()
    root = tsconfig or checkout / "tsconfig.json"
    if not root.is_file():
        return []
    tree = load_or_build_tree(checkout, tree_path)
    try:
        # by the path tsc reads it by, a link's own: it reads the references from there
        root_rel = posix_path(str(Path(os.path.abspath(root)).relative_to(checkout)))
    except ValueError:
        return []
    entry = tree.entry(root_rel)
    if entry is None:
        return []
    if not entry["parsed"]:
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
        disc.add(directory, scope_dedupe=True)
    if not disc.members:
        return []  # the root names no member at all: a regular single project
    if entry["fileNames"] or entry["declaresFiles"]:
        disc.add(".")
    if expanded is not None:
        expanded.update(disc.expanded)
    return disc.members


def umbrella_configs(checkout: Path, tree_path: Path | None = None) -> frozenset[str]:
    """The checkout-relative names of the umbrella configs the member list is read from
    (`discover_umbrella_projects`): the root tsconfig.json when it names members, and each
    config discovery expanded through, under each name git can report a change of it by
    (`_reported_names`), a link on the way included. No member owns one, and editing
    one, or retargeting a link to one, can add a member or drop one, whose files then no
    member owns."""
    expanded: set[str] = set()
    if not discover_umbrella_projects(checkout, expanded=expanded, tree_path=tree_path):
        return frozenset()
    root = checkout.resolve()
    hubs = {"tsconfig.json", *expanded}
    return frozenset(name for hub in hubs for name in _reported_names(root / hub, root, root))


# not a setting: the largest blob a config is read from at a window's base. A config is
# a few KB, though a valid one with thousands of `paths` entries can be larger; one past
# this is not read and counts as a hub (`hubs_at`), so the full set rebuilds
_BASE_CONFIG_LIMIT = 1 << 20


def hubs_at(
    checkout: Path, commit: str, paths: Iterable[str], projects: Iterable[str] = ()
) -> set[str]:
    """Of `paths`, the names that held an umbrella config at `commit`, or a link a hub's
    path can pass through: one named as a config (`.json`), or one that does not lead to
    a regular file there (`_resolved`). A hub that turns into a project, by an edit or a
    link's retarget, drops the members it named, and a member that does not run can own
    their files then (one whose directory holds theirs); no hub at the head names the
    change (`umbrella_configs`). Such a link to anything else counts too: the full set
    rebuilds where a narrower one would do. A file is read only by a name a project's
    config has, a tsconfig, a jsconfig or the own config of one of `projects`
    (`_member_stop_config`), or by one a `.json` link leads to, one at a time and up to
    the read limit; one past it counts, unread. A hub of another name that turned into
    a project is that project's own config at the head, and one no reference reaches
    there left the member list through a change to the config that named it, which keeps
    the full set itself; so a JSON file of a hub's shape, or one past the limit, that no
    reference reaches, such as a fixture, is not read."""
    wanted = {posix_path(p) for p in paths if not is_typescript_path(p)}
    if not wanted:
        return set()
    tree = _tree_at(checkout, commit, wanted)
    targets = dict(_read_blobs(checkout, list(tree.links.values())))
    links = {name: targets[oid].decode("utf-8", "replace") for name, oid in tree.links.items()}
    held = {
        name
        for name in links.keys() & wanted
        if name.endswith(".json") or _resolved(name, links) not in tree.files
    }
    linked = {_resolved(name, links) for name in links if name.endswith(".json")}
    stops = {_member_stop_config(project) for project in projects}
    configs = {
        oid: [n for n in names if _config_named(n) or n in stops or n in linked]
        for oid, names in tree.asked.items()
    }
    asked = {oid: names for oid, names in configs.items() if names}
    sizes = _sizes_at(checkout, list(asked))
    readable = [oid for oid in asked if sizes[oid] <= _BASE_CONFIG_LIMIT]
    held.update(n for oid, names in asked.items() if sizes[oid] > _BASE_CONFIG_LIMIT for n in names)
    for oid, data in _read_blobs(checkout, readable):
        names = asked[oid]
        try:
            config = load_tsconfig(Path(names[0]), data)
        except (ValueError, RecursionError):  # no JSON object, or one nested too deep
            continue
        if is_umbrella_tsconfig(config):
            held.update(names)
    return held


def covered_moved(
    tree: _Tree, checkout: Path, base: str | None, edited: list[str], deleted: list[str]
) -> bool:
    """Whether a TypeScript file the window adds or deletes can add or drop a member an
    umbrella's `include` covers (`_covered_umbrella`): discovery makes a config under the
    root, or under a config a reference names, a member while its compiler file list shares
    a file with the umbrella's, so a window whose added files alone make that overlap, or
    that deletes a file the directories of both hold while they share none, can move the
    member list, and no config change names it. The file lists are the head's; a deleted
    file's lists are unknown, so it counts where both directories hold it. A file added
    is one `git diff` from `base` lists as added, any changed one without a base."""
    added = _added_at(checkout, base, frozenset(p for p in edited if is_typescript_path(p)))
    gone = [posix_path(p) for p in deleted if is_typescript_path(p)]
    if not added and not gone:
        return False
    extended = _extended_config_paths(tree)
    configs = [
        entry
        for entry in tree.configs.values()
        if entry["parsed"] and not _is_base_config(tree, entry["path"], extended)
    ]
    holding = {e["path"] for e in configs if added & set(e["fileNames"])}
    for umbrella in {"tsconfig.json", *_referenced_config_paths(tree)}:
        entry = tree.entry(umbrella)
        if entry is None or not entry["parsed"] or not entry["fileNames"]:
            continue
        scope, files = _config_dir(umbrella), set(entry["fileNames"])
        for other in configs:
            directory = _config_dir(other["path"])
            if other["path"] == umbrella or directory == scope or not _under(scope, directory):
                continue
            beneath = [p for p in gone if _under(scope, p) and _under(directory, p)]
            if not beneath and not (umbrella in holding and other["path"] in holding):
                continue
            shared = files & set(other["fileNames"])
            if not shared - added and (shared or beneath):
                return True
    return False


def workspace_moved(checkout: Path, commit: str, paths: Iterable[str]) -> bool:
    """Whether the window from `commit` adds or drops a workspace member, a package
    directory discovery names for its named `package.json` beside a `tsconfig.json`
    (`_workspace_package_dirs`): one of `paths` is either file of a directory that is a
    member at one end and not at the other. Such a member is named by no umbrella config,
    so no hub change names the move, and a member that went has files no build compiles.
    At the base a link counts as the file, unread. A workspace root that turns into one or
    out of one changes a shared file (`is_shared_change`)."""
    files = ("tsconfig.json", "package.json")
    dirs = {
        directory
        for path in paths
        if PurePosixPath(path).name in files
        and (directory := posix_path(str(PurePosixPath(path).parent))) != "."
        and not any(part == "node_modules" or part.startswith(".") for part in directory.split("/"))
    }
    if not dirs or not _is_workspace(checkout):
        return False
    tree = _tree_at(checkout, commit, {f"{d}/{name}" for d in dirs for name in files})
    held = {name for names in tree.asked.values() for name in names} | tree.links.keys()
    manifests = {
        oid: found
        for oid, names in tree.asked.items()
        if (found := [name for name in names if name.endswith("/package.json")])
    }
    named = {name for name in tree.links if name.endswith("/package.json")}
    for oid, data in _read_blobs(checkout, list(manifests)):
        if _names_a_package(data):
            named.update(manifests[oid])
    base = {d for d in dirs if f"{d}/tsconfig.json" in held and f"{d}/package.json" in named}
    head = set(_workspace_package_dirs(checkout))
    return any((d in head) != (d in base) for d in dirs)


def _names_a_package(data: bytes) -> bool:
    """Whether a `package.json`'s bytes hold a non-empty `name`, read as
    `scip_ts_paths.workspace_packages` reads one (`scip_ts_paths.manifest`)."""
    manifest = _rewrite().manifest(data)
    name = manifest.get("name") if isinstance(manifest, dict) else None
    return isinstance(name, str) and bool(name)


class _CommitTree(NamedTuple):
    """A commit's tree as `hubs_at` reads it."""

    files: frozenset[str]  # every regular file, read only when an asked name is a link
    links: dict[str, bytes]  # every link, by name: its blob, the name it holds
    asked: dict[bytes, list[str]]  # the blob of an asked regular file -> its asked names


def _listing_at(checkout: Path, commit: str) -> bytes:
    """`git ls-tree -r` of `commit`, read once where it is a full object name, which names
    one tree for good (`_held_listing`): a window reads its base's tree for each manifest
    check (`exports_moved`, `sources_moved_for`), and a large tree takes a third of a
    second to list. A name a later commit can move is read each time."""
    if _OBJECT_ID.fullmatch(commit.encode()):
        return _held_listing(checkout, commit)
    return _git_out(checkout, "ls-tree", "-r", "-z", "--full-tree", commit)


@functools.lru_cache(maxsize=2)
def _held_listing(checkout: Path, commit: str) -> bytes:
    """`git ls-tree -r` of the commit of the full object name `commit`, once."""
    return _git_out(checkout, "ls-tree", "-r", "-z", "--full-tree", commit)


def _tree_at(checkout: Path, commit: str, asked: set[str]) -> _CommitTree:
    """`commit`'s links and the blobs of its `asked` regular files (`git ls-tree`), and its
    regular files when an asked name is a link, the one case that reads them. A name that
    is not UTF-8 is left out, as `_entries` reads none: a window's lists hold none
    (`_read_lines`), but a link's name `manifest_links` gives can be one, which a caller
    reads by its bytes (`_followed_at`)."""
    listed = _listing_at(checkout, commit)
    links: dict[str, bytes] = {}
    found: dict[bytes, list[str]] = {}
    for mode, kind, oid, name in _entries(listed):
        if mode == b"120000":
            links[name] = oid
        elif kind == b"blob" and name in asked:
            found.setdefault(oid, []).append(name)
    files: frozenset[str] = frozenset()
    if asked & links.keys():
        regular = (
            n for mode, kind, _, n in _entries(listed) if kind == b"blob" and mode != b"120000"
        )
        files = frozenset(regular)
    return _CommitTree(files, links, found)


def _entries(listed: bytes) -> Iterator[tuple[bytes, bytes, bytes, str]]:
    """(mode, type, object id, name) of each `git ls-tree -z` record whose name is UTF-8."""
    for record in filter(None, listed.split(b"\0")):
        meta, _, raw = record.partition(b"\t")
        try:
            name = raw.decode()
        except UnicodeDecodeError:
            continue
        mode, kind, oid = meta.split()
        yield mode, kind, oid, name


_OBJECT_ID = re.compile(rb"[0-9a-f]{40}|[0-9a-f]{64}")


def _followed_at(
    checkout: Path, commit: str, names: list[str]
) -> tuple[dict[str, bytes], set[str]]:
    """The blob each of `names` leads to at `commit`, read through the links on its way in
    the tree, a link to a directory included (`git cat-file --batch-check
    --follow-symlinks`), by name, and the names whose read leads out of the tree, to
    nothing or round in a loop, or that the batch input cannot name: one holding a
    newline, which ends its line, or a NUL, which git reads it up to, or ending in a
    carriage return, which git strips, or one no file system path spells
    (`_spells_a_path`). A name that is no UTF-8, as `os.fsdecode` gives one from a file
    system name, is read by its bytes (`os.fsencode`). A name the tree holds no file at is
    in neither. git answers a link it cannot follow on two lines: `dangling`, `loop` or
    `notdir` with the name asked, or `symlink` with the target outside the tree, of the
    size the header gives; a name it cannot find, on one, after the name."""
    unread = {
        name for name in names if "\n" in name or name.endswith("\r") or not _spells_a_path(name)
    }
    asked = [name for name in names if name not in unread]
    if not asked:
        return {}, unread
    payload = b"".join(os.fsencode(f"{commit}:{name}") + b"\n" for name in asked)
    out = _git_out(checkout, "cat-file", "--batch-check", "--follow-symlinks", stdin=payload)
    found: dict[str, bytes] = {}
    at = 0
    for name in asked:
        end = out.find(b"\n", at)
        line, at = out[at:end], end + 1
        kind, _, rest = line.partition(b" ")
        if kind in (b"dangling", b"loop", b"notdir"):
            at = out.find(b"\n", at) + 1  # the name asked, which holds no newline
            unread.add(name)
        elif kind == b"symlink":
            at += int(rest) + 1  # the target, which can hold one
            unread.add(name)
        elif _OBJECT_ID.fullmatch(kind) and rest.startswith(b"blob "):
            found[name] = kind
    return found, unread


def _sizes_at(checkout: Path, oids: list[bytes]) -> dict[bytes, int]:
    """Each blob's size, through one `git cat-file --batch-check`, which reads no blob."""
    if not oids:
        return {}
    out = _git_out(checkout, "cat-file", "--batch-check", stdin=b"".join(o + b"\n" for o in oids))
    return {oid: int(line.split()[2]) for oid, line in zip(oids, out.splitlines(), strict=True)}


def _read_blobs(checkout: Path, oids: list[bytes]) -> Iterator[tuple[bytes, bytes]]:
    """(object id, bytes) of each blob, one at a time through one `git cat-file --batch`,
    so a window's files are never held at once; `_tree_at` listed them. One git cannot
    read raises `CalledProcessError`."""
    if not oids:
        return
    args = ["git", "-C", str(checkout), "cat-file", "--batch"]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as git:
        assert git.stdin is not None and git.stdout is not None
        for oid in dict.fromkeys(oids):
            git.stdin.write(oid + b"\n")
            git.stdin.flush()
            header = git.stdout.readline().split()  # "<oid> blob <size>"
            if len(header) != 3:
                raise subprocess.CalledProcessError(1, args, stderr=b"no blob " + oid)
            size = int(header[2])
            data = git.stdout.read(size)
            git.stdout.read(1)  # the newline after the body
            yield oid, data
        git.stdin.close()


def _resolved(name: str, links: dict[str, str]) -> str | None:
    """The tree path the link `name` leads to, as the kernel resolves it from the link's
    directory: each link on the way is followed from its own directory, a `..` leaves
    the directory walked into, and 40 links in one lookup end it. None for an absolute
    target, one that leaves the tree, or a lookup past 40 links. Git tracks no file past
    a link, so the link's own directory holds none on its path."""
    walked: list[str] = []
    todo = name.split("/")
    hops = 0
    while todo:
        part = todo.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not walked:
                return None
            walked.pop()
            continue
        walked.append(part)
        target = links.get("/".join(walked))
        if target is None:
            continue
        hops += 1
        if hops > 40 or target.startswith("/"):
            return None
        walked.pop()
        todo = target.split("/") + todo
    return "/".join(walked)


def _git_out(checkout: Path, *args: str, stdin: bytes | None = None) -> bytes:
    """git's output in the checkout; a failure raises `CalledProcessError` with git's
    stderr, which `filter` prints."""
    return subprocess.run(
        ["git", "-C", str(checkout), *args], input=stdin, capture_output=True, check=True
    ).stdout


def _closure_configs(tree: _Tree, project: str, checkout: Path | None) -> set[str]:
    """Every config path in a project's reference closure (including its own)."""
    start = _member_config(project, checkout)
    seen: set[str] = set()
    stack = [start]
    out: set[str] = set()
    while stack:
        config = stack.pop()
        if config in seen:
            continue
        seen.add(config)
        out.add(config)
        entry = tree.entry(config)
        if entry is None or not entry["parsed"]:
            continue
        for ref in entry["projectReferences"]:
            stack.append(_member_config(_reference_project(config, ref), checkout))
    return out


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


def manifests_above(checkout: Path, projects: Iterable[str]) -> frozenset[str]:
    """The `package.json` files the checkout holds in each of `projects`' directories and
    in each directory above one but the checkout root, whose own is shared
    (`is_shared_change`)."""
    found: set[str] = set()
    for project in projects:
        scope = Path(project_scope(project))
        for directory in (scope, *scope.parents):
            name = f"{directory.as_posix()}/package.json"
            if directory != Path(".") and os.path.isfile(checkout / name):
                found.add(name)
    return frozenset(found)


def manifest_links(checkout: Path, projects: Iterable[str]) -> dict[str, frozenset[str]]:
    """The `package.json` names the filter and the config check read a change of by name,
    each tracked one and each in or above one of `projects`' directories, by each other
    name git can report a change of one under (`_reported_names`): the file a link among
    them names, and each link on the way. TypeScript reads a manifest through its links,
    so a window that changes only the file one leads to changes that manifest."""
    root = checkout.resolve()
    listed = _git_out(checkout, "ls-files", "-z", "--", ":(glob)**/package.json")
    names = {os.fsdecode(name) for name in listed.split(b"\0") if name}
    for project in projects:
        scope = Path(project_scope(project))
        names.update(f"{d.as_posix()}/package.json" for d in (scope, *scope.parents))
    links: dict[str, set[str]] = {}
    for name in map(posix_path, names):
        for other in _reported_names(checkout / name, checkout, root) - {name}:
            links.setdefault(other, set()).add(name)
    return {other: frozenset(found) for other, found in links.items()}


def _with_links(paths: list[str], links: dict[str, frozenset[str]]) -> list[str]:
    """`paths`, and the manifest each one stands for (`manifest_links`)."""
    return [*paths, *(name for p in paths for name in sorted(links.get(posix_path(p), ())))]


# The fields an import of a package resolves by: those the workspace rewrite reads a
# package's aliases from (`scip_ts_paths.py` `workspace_packages`, `paths_for`), and those
# the compiler reads beside them where it resolves the package itself (`typings`,
# `typesVersions`), or a relative import of the manifest's directory, which names no
# package (`main`, `types`, `typings`, `typesVersions`): each is compared, named or not
_ALIAS_FIELDS = ("name", "exports", "types", "typings", "typesVersions", "module", "main")

# The fields the imports of a package's own files resolve by, a `#` import (`imports`) and
# the conditions of the format `type` gives them: they move another member's program where
# a link it reads leads to those files (`sources_moved_for`, `_Links.leads_into`), and the
# members whose directory, or a file their runs compile, it is the nearest manifest to
# (`_nearest_above`, `_scoped_runs`). A limit: a member that reaches them through a relative
# import or a `paths` alias alone, its own or the rewrite's, moves too, but the check, which
# reads no member's import specifiers, does not select it
_SCOPE_FIELDS = ("imports", "type")

# The fields the compiler tells two copies of one package apart by (its package id): a
# window that changes one of them in a plain directory's manifest, which a link in a
# `node_modules` leads to, moves a member that reaches that copy and another one, which
# the compiler merged with it or now does (`sources_moved_for`)
_IDENTITY_FIELDS = ("name", "version", "peerDependencies")


def _field_texts(data: object, names: tuple[str, ...]) -> tuple[str, ...]:
    """A manifest's fields `names`, each as its JSON text, every one `null` for no JSON
    object, as for no manifest. The text keeps the order of an object's keys, which the
    rewrite and the compiler read: a condition no standard one matches takes the first
    target (`scip_ts_paths._pick`)."""
    fields = data if isinstance(data, dict) else {}
    return tuple(json.dumps(fields.get(field)) for field in names)


def _alias_fields(data: object) -> tuple[str, ...]:
    """A manifest's `_ALIAS_FIELDS` (`_field_texts`)."""
    return _field_texts(data, _ALIAS_FIELDS)


def _scope_fields(data: object) -> tuple[str, ...]:
    """A manifest's `_SCOPE_FIELDS` (`_field_texts`)."""
    return _field_texts(data, _SCOPE_FIELDS)


def _identity_fields(data: object) -> tuple[str, ...]:
    """A manifest's `_IDENTITY_FIELDS` (`_field_texts`)."""
    return _field_texts(data, _IDENTITY_FIELDS)


def exports_moved(checkout: Path, base: str | None, paths: Iterable[str]) -> bool:
    """Whether a window that changes `paths` moves an import of a member through a
    package's manifest: one changes, adds or deletes a `package.json` the workspace
    rewrite reads (`scip_ts_paths.py`), outside node_modules and dot-directories, whose
    name or targets (`_ALIAS_FIELDS`) differ at `base`; one in a dot-directory counts
    where a link leads the compiler there (`_Links.leads_into`). The rewrite maps each
    package's name to the source of the file those name in each other member's config, and
    without it the compiler follows the workspace's link in node_modules to the package
    and resolves the import by its `exports`, `types`, `typings`, `typesVersions` and
    `main`, so the window moves an import of a member whose files it does not change,
    whether the rewrite runs or not. A manifest that names no package moves one too, by
    any of those fields: a relative import of its directory resolves by its `main`,
    `types`, `typings` and `typesVersions`. A manifest the base holds as a link, or below
    a link to a directory, is read through it to the file it leads to in the tree, as
    TypeScript reads it (`_followed_at`). Without `base`, or where the base's link leads
    out of the tree or to nothing, or its manifest is past the read limit, each such
    `package.json` moves one."""
    wanted = {
        path
        for path in map(posix_path, paths)
        if Path(path).name == "package.json"
        and "node_modules" not in Path(path).parts
        and not any(part.startswith(".") for part in Path(path).parts[:-1])
    }
    return bool(_fields_moved(checkout, base, wanted)[0])


def _fields_moved(
    checkout: Path,
    base: str | None,
    wanted: set[str],
    fields: tuple[Callable[[object], tuple[str, ...]], ...] = (_alias_fields,),
) -> tuple[frozenset[str], ...]:
    """For each of `fields`, the `package.json` files of `wanted` whose fields it reads
    differ at `base`, all from one read of the base: one the base holds as a link, or
    below a link to a directory, read through it to the file it leads to in the tree, as
    TypeScript reads it (`_followed_at`), and each of them without `base`, or where the
    base's link leads out of the tree or to nothing, or its manifest is past the read
    limit."""
    if not wanted or not base:
        return tuple(frozenset(wanted) for _ in fields)
    tree = _tree_at(checkout, base, wanted)
    asked = {oid: list(names) for oid, names in tree.asked.items()}
    unknown: set[str] = set()
    if rest := sorted(wanted.difference(*tree.asked.values())):  # links, absent names
        followed, unread = _followed_at(checkout, base, rest)
        unknown |= unread
        for name, oid in followed.items():
            asked.setdefault(oid, []).append(name)
    for oid, size in _sizes_at(checkout, list(asked)).items():
        if size > _BASE_CONFIG_LIMIT:
            unknown.update(asked.pop(oid))
    read = _rewrite().manifest  # as the rewrite reads a manifest
    before: dict[str, object] = {}
    for oid, data in _read_blobs(checkout, list(asked)):
        before.update(dict.fromkeys(asked[oid], read(data)))
    moved: list[set[str]] = [set(unknown) for _ in fields]
    for path in wanted - unknown:
        try:
            head = read((checkout / path).read_bytes())
        except OSError:  # deleted at the head, or no file there
            head = None
        for found, field in zip(moved, fields, strict=True):
            if field(head) != field(before.get(path)):
                found.add(path)
    return tuple(frozenset(found) for found in moved)


def sources_moved(
    checkout: Path,
    base: str | None,
    changed: Iterable[str],
    deleted: Iterable[str],
    projects: Iterable[str] = (),
    *,
    paths: bool = True,
) -> bool:
    """Whether a window that changes `changed` and deletes `deleted` moves an import of a
    package, through an alias or a link or by the package's own name
    (`sources_moved_for`)."""
    moved = sources_moved_for(checkout, base, changed, deleted, projects, paths=paths)
    return moved.aliased or bool(moved.by_name)


class SourcesMoved(NamedTuple):
    """What a window moves (`sources_moved_for`): an alias the rewrite writes, the
    resolution of a package another config reaches through a link, or a copy of a package
    in a `node_modules` (`_Links.copied`), which can move an import of every member; and
    the projects whose files import a package by its own name whose resolution the window
    moves, `""` for a config of no project."""

    aliased: bool
    by_name: frozenset[str]


def sources_moved_for(
    checkout: Path,
    base: str | None,
    changed: Iterable[str],
    deleted: Iterable[str],
    projects: Iterable[str] = (),
    *,
    paths: bool = True,
) -> SourcesMoved:
    """What a window that changes `changed` and deletes `deleted` moves (`SourcesMoved`):
    whether it moves an alias the workspace rewrite writes into the configs of the members
    (`scip_ts_paths.py`) through a file it adds or deletes, the manifests' fields left
    as they are (`exports_moved` reads those). Without the rewrite (not `paths`) the
    compiler resolves a package a member reaches through a link in node_modules, in or
    above a directory of its files or below one (`_Links.reaching`), by the importing
    file's conditions, so the window moves an import of such a package alone, where it
    adds or deletes a file the compiler can take for one of its entries or changes a
    link on the way to one (`_resolution_moved`), `src/index.ts` or `src/index.d.ts`
    beside the `src/index.js` of a `require` export the rewrite does not read among
    them. The rewrite maps a package's export to the first file it finds of the forms
    the export's target can have, `src/index.ts` before `src/index/index.ts` for
    `./dist/index.js`, and a pattern export to each entry of its target's source root
    (`scip_ts_paths.package_sources`), so moving `src/index.ts` to `src/index/index.ts`
    moves the import of each member that names the package, though the window changes
    none of its files. Each package of the checkout (`workspace_packages`) that a config
    the rewrite patches takes aliases of (`scip_ts_paths.received`) resolves over the
    checkout and over the base (`_FilesAtBase`), and the window moves an alias where the
    two differ. A config the rewrite cannot read (`scip_ts_paths.in_effect`) it leaves
    as it is, as it does a project a config references (`_references`) that is not one it
    patches, so the compiler resolves a package such a config reaches through a link as
    it does without the rewrite. So does a config the rewrite patches, for an entry it can
    resolve through a link (`_through_link`): one with no source at an end of the window,
    the bare name, where the package's `exports` lists subpaths alone, which Node10 and
    `bundler` with `resolvePackageJsonExports: false`, which read no `exports`, resolve by
    its fields and `index`, or a subpath below an entry of a pattern export, which it
    never aliases; one an alias in effect for the config takes, its own or one its
    `extends` chain gives it, which the rewrite leaves as it is and which is not resolved
    here, so it counts whether it finds a file or not; or one whose alias names a file no
    module suffix of the config finds, as where they hold no empty entry. The alias of any
    other entry resolves before a link. With the rewrite or without it, the compiler tries
    each `moduleSuffixes` entry of each such config, and of each config the rewrite
    patches, on each name, `src/index.native.ts` before the `src/index.ts` an alias names
    under `.native`, and under suffixes with no empty entry, where none finds the file,
    the alias's name with each extension it adds, `src/index.native.tsx` among them, so a
    file it adds or deletes of such a name moves the import too (`_suffixed`,
    `_each_extension`). A config's suffixes, resolution and output options are those of
    the configs the compiler reads, each `extends` entry followed as it follows one
    (`_compiled_extends`), whatever file a lookup by the entry's path finds; where they
    are unknown, any module the window adds or deletes below a package the config takes
    moves the import, through an alias or a link. The configs read are those of
    `projects`, or without them the ones the indexer builds with no member list: the
    checkout's `tsconfig.json`, where discovery reads it as one project, whether a
    `package.json` lies beside it or not, and each package's, which a workspace's listing
    gives it. The rewrite patches the config of each of `projects`, or without them each
    package's `tsconfig.json`, so a package no other config takes the aliases of, such as
    the one package of a checkout, moves no alias. It reads the packages with the stub
    `package.json` the harness writes into a member that holds neither a `tsconfig.json`
    nor a `package.json` (`_stubbed`), which owns its generated config then: such a member
    `packages/lib/examples`, inside `@x/lib`, takes the aliases of `@x/lib`. A changed
    path the window's diff lists as added is an added one, and without `base` each changed
    path is. A path the window changes where a link lies at either end of it
    (`_relinked_at`), a link retargeted, added or deleted, or a file turned into a link or
    back, moves an alias where a read of the sources the rewrite takes at the head passes
    it (`_reads_through`): the files the base resolved through it are not read here. With
    the rewrite or without it, such a link moves the import of a package's name where it
    lies on the way from a `node_modules/<name>` a config reads to what that leads to at
    the head, or at the path of one (`_Links.passed`): retargeting `packages/lib` from one
    version's tree to another's, where `node_modules/@x` is a link to `packages`, moves it
    though neither tree changes, and so does a copy of a package of the checkout the
    window adds or deletes in a `node_modules`, or behind a link on the way to one, or
    whose `package.json` there it changes, `exports_moved` reading those outside
    node_modules and dot-directories, or one in a dot-directory a link leads to
    (`_Links.leads_into`), or a file a link in a copy, or a field of its manifest, leads
    to (`_Links.copied`); `changed` holds a manifest a link names where the window changes
    its file (`manifest_links`). So does one whose `imports` or `type` it changes, or its
    `name`, `version` or `peerDependencies`, which the compiler merges two copies of a
    package by, where a link a config reads leads to its package (`_SCOPE_FIELDS`), and
    for those, where a config resolves the package through the link rather than by an
    alias the rewrite writes (`_IDENTITY_FIELDS`). Any other edit adds or
    deletes nothing, and a file no resolution reaches, or under the rewrite one it reaches
    after the file it takes, moves no alias. The files of a package also import it by its
    own name, by its `exports`, and a `#` import by its `imports`, with no link and no
    alias, under the resolutions that read them (`InEffect.package_scoped`, or where a
    config's options are unknown), and through a link back to it in a `node_modules`
    inside the package, or in or above its directory or that of a config it holds, from
    any of its files, one whose nearest `package.json` is another, or one the compiler
    reads as `{}`, among them: the configs the package holds innermost, whose directory
    holds it, or whose `include` or `files`, its own or those its `extends` chain gives
    it, reach into it, reach it so, whether it lies in a plain directory or in a
    dot-directory (`_self_named`, `_included_elsewhere`, `_DotWalks`), each with its own
    suffixes, and the window moves their projects' imports where it adds or deletes a file
    such an import can take (`_resolution_moved`, `by_name`), each form an export can be
    emitted from among them, or changes a link on the way to one."""
    deleted = frozenset(map(posix_path, deleted))
    changed = frozenset(map(posix_path, changed))
    added = _added_at(checkout, base, changed)
    relinked = _relinked_at(checkout, base, changed | deleted)
    # each `package.json` the window changes that `exports_moved` leaves out, in a
    # `node_modules` or a dot-directory: a copy's moves the import of its name, or one a
    # link leads the compiler to, by any field, the `version` and `peerDependencies` the
    # compiler merges two copies by among them (`_Links.copied`, `_Links.leads_into`); and
    # each other whose `imports` or `type` moved at the base, which moves the program of a
    # member a link leads to its package (`_SCOPE_FIELDS`), or whose package id did, which
    # moves one where a link leads the compiler to it (`_IDENTITY_FIELDS`)
    named = {path for path in changed if path.rpartition("/")[2] == "package.json"}
    manifests = frozenset(
        path
        for path in named
        if any(part == "node_modules" or part.startswith(".") for part in path.split("/")[:-1])
    )
    scope_moved, identity_moved = _fields_moved(
        checkout, base, named - manifests, (_scope_fields, _identity_fields)
    )
    leading = scope_moved | identity_moved | manifests
    if not added and not deleted and not relinked and not leading:
        return SourcesMoved(False, frozenset())
    rewrite = _rewrite()
    root = checkout.resolve()
    tree = rewrite.package_tree(root)
    scopes = tree.scopes
    packages = [package for package in scopes if package[0]]  # `workspace_packages`
    real = {pkg_dir for _name, pkg_dir, _data in packages}
    projects = list(projects)
    # each config with the project it is of, "" for each config of no project read with
    # no member list, which the rewrite patches where it lies beside a named package
    tops = dict.fromkeys([root, *(pkg_dir for _name, pkg_dir, _data in scopes)])
    configs = [(root / project_scope(p), _indexer_config(root, p), p) for p in projects] or [
        (top, top / "tsconfig.json", "") for top in tops if (top / "tsconfig.json").exists()
    ]
    members = [root / posix_path(project).rstrip("/") for project in projects]
    seen = [*packages, *(("", member, {}) for member in members if _stubbed(member))]
    aliased: dict[Path, tuple[str, Path, dict[str, Any]]] = {}
    # of those, the packages the compiler resolves itself, through a link: from a config the
    # rewrite leaves as it is, each entry (None), or from one it patches, the entries it
    # can resolve through a link (`_through_link`), and each where the suffixes the
    # compiler tries on its aliases are unknown, with, for each config it patches, the
    # packages a file of it can resolve through a link (`_Links.reaching`), its options in
    # effect and the number of its alias keys and suffixes
    linked: dict[Path, frozenset[str] | None] = {}
    patching: dict[Path, list[tuple[frozenset[Path], Any, int]]] = {}
    # the packages configs reach by their own name (`_self_named`), with the projects of
    # those configs by the suffixes each tries (None where unknown) and whether it reads an
    # output path as its source (`_emitted`)
    named: dict[Path, tuple[tuple[str, Path, dict[str, Any]], dict[_Tries, set[str]]]] = {}
    # of those, the ones a link in a `node_modules` inside them, or in or above their own
    # directory or that of a config they hold innermost, leads back to (`_Links`)
    linked_back: set[Path] = set()
    # one number for each set of alias keys and suffixes the patched configs have
    shapes: dict[tuple[frozenset[str], tuple[str, ...]], int] = {}
    # the module suffixes of the configs that take each package, the packages a config
    # whose suffixes are unknown takes, and those a config it patches takes under suffixes
    # with no empty entry
    suffixes: dict[Path, set[str]] = {}
    unknown: set[Path] = set()
    bare: set[Path] = set()
    dots = _DotWalks(root, rewrite, tree.hidden)  # what the dot-directories hold
    # the named packages in dot-directories: a link leads to one as to any other, while the
    # rewrite, whose walk passes over them, writes no alias of one
    dotted = [pkg for pkg in dots.scopes(root) if pkg[0]]
    unaliased = {pkg_dir for _name, pkg_dir, _data in dotted}
    exporting = real | unaliased
    # where node_modules lead
    links = _Links(root, tree.linking, [*packages, *dotted], dots, tree.directory_links)
    parent_reads: _ParentReads = {}  # what each node_modules gives an `extends` entry
    extended = _compiled_extends(parent_reads)
    patched = {
        config_file
        for config, config_file, _project in configs
        if projects or config in real  # `scip_ts_paths.main`: each package's `tsconfig.json`
    }
    by_dir = {pkg[1]: pkg for pkg in packages}
    # the package scopes, a stub's among them, and those whose files can import them by
    # their own name, or by a `#` import (`_fielded`)
    scoped = [*scopes, *(pkg for pkg in seen if not pkg[0])]
    fielded = list(filter(_fielded, scopes))
    # whether a link in a `node_modules` inside each package, or in or above its own
    # directory, leads back to it (`_Links`), read once for every config that reaches it
    links_back: dict[Path, bool] = {}
    # each of `configs`, and each config a reference of one reaches, which the indexer
    # builds under its own options and the rewrite patches only where it is one of them
    todo, visited = list(configs), set[Path]()
    while todo:
        config, config_file, project = todo.pop(0)
        if config_file in visited:
            continue
        visited.add(config_file)
        # the options as the compiler reads them, which it builds the project under
        # (`_compiled_extends`)
        compiled = rewrite.in_effect(config_file, extended)
        own = None if compiled is None else compiled.tried
        todo += [(ref.parent, ref, project) for ref in _references(config_file)]
        # and, for a config the rewrite patches, as the rewrite reads them, each `extends`
        # entry found by its path, which it writes its aliases over; one it cannot read it
        # leaves as it is (`in_effect`)
        options = rewrite.in_effect(config_file) if paths and config_file in patched else None
        left = options is None
        if not left:
            if compiled is not None:  # the compiler tries its own suffixes on the aliases
                options = options._replace(suffixes=compiled.suffixes)
            shape = (frozenset(options.paths or ()), options.tried)
            shape_id = shapes.setdefault(shape, len(shapes))
        holder = rewrite.owner(config, seen)
        elsewhere = _included_elsewhere(config, config_file, root, parent_reads)
        # the packages a file of the config can resolve through a link (`_Links`)
        reaching = links.reaching(config, elsewhere)
        # each package the config reaches by its own name: by its `exports` and `imports`,
        # or through a link alone (True), which the compiler reads by every entry
        reached: dict[Path, tuple[tuple[str, Path, dict[str, Any]], bool]] = {}
        if compiled is None or compiled.package_scoped:
            for top in (config, *elsewhere):
                dot_scopes = dots.scopes(top)  # in dot-directories in, below or above it
                fields = [*fielded, *filter(_fielded, dot_scopes)]
                for pkg in _self_named(top, rewrite.owner(top, [*scoped, *dot_scopes]), fields):
                    reached[pkg[1]] = (pkg, False)
        # a file of the holder, or of a package the config reaches by its own name, whose
        # nearest `package.json` is another, or under a resolution that reads no own name,
        # resolves the package's name through a `node_modules` from its own directory up:
        # a link back from a directory inside the package, from the package's own or one
        # above it, or for the holder from the config's, leads it there, by the entries
        # its own name reads where that reaches it too, else by every entry
        for pkg_dir in {*reached, *([holder] if holder in by_dir else [])}:
            pkg = reached[pkg_dir][0] if pkg_dir in reached else by_dir[pkg_dir]
            if not pkg[0]:
                continue
            if pkg_dir not in links_back:
                inside = pkg_dir in links.within([pkg_dir])
                links_back[pkg_dir] = inside or pkg_dir in links.up(str(pkg_dir))
            if links_back[pkg_dir] or (pkg_dir == holder and holder in reaching):
                linked_back.add(pkg_dir)
                reached.setdefault(pkg_dir, (pkg, True))
        for pkg_dir, (pkg, by_link) in reached.items():
            tried = None if own is None else frozenset(own)
            tries = (tried, _emitted(config, pkg_dir, compiled), by_link)
            named.setdefault(pkg_dir, (pkg, {}))[1].setdefault(tries, set()).add(project)
        # the rewrite gives a config the aliases of each package but its holder (`received`);
        # the compiler resolves one it gives none of through a link alone
        for pkg in [*seen, *dotted]:
            if pkg[1] == holder or pkg[1] not in exporting:  # a stub exports nothing
                continue
            through = left or pkg[1] in unaliased
            if through and pkg[1] not in reaching:
                continue
            aliased[pkg[1]] = pkg
            if through or own is None:
                # through a link, or by an alias the compiler tries suffixes unknown here
                # on, which can then take any module below the package (`unknown`)
                linked[pkg[1]] = None
            if not through:
                patching.setdefault(pkg[1], []).append((reaching, options, shape_id))
                if "" not in options.tried:
                    bare.add(pkg[1])
            suffixes.setdefault(pkg[1], {""}).update(own or ())
            if own is None:
                unknown.add(pkg[1])
    at_base = _FilesAtBase(root, added, deleted)
    # each moved own-name resolution, then those of packages a source of which names them
    touched = added | deleted
    window = (at_base, touched, relinked)
    own_at = _OwnAt(root, rewrite, links, window)
    moving = _named_moving(root, rewrite, named, window, linked_back, own_at)
    moved_packages = [pkg for pkg, _reaching in moving]
    every_scope = [*scoped, *dots.walked_scopes()]
    naming = _naming_themselves(root, rewrite, moved_packages, every_scope, linked_back)
    by_name = frozenset(
        project for pkg, reaching in moving if pkg[1] in naming for project in reaching
    )
    reach = _Reach(aliased, linked, patching, suffixes, unknown, bare, own_at)
    # with the rewrite or without it: a link on the way from an entry, or a copy (`_Links`)
    moved = (
        links.leads_into(scope_moved | manifests)
        or (bool(relinked) and links.passed(relinked))
        or links.copied(touched | manifests)
        or _aliased_moved(root, rewrite, reach, at_base, touched, relinked)
        # a package id counts where a config resolves the package through a link, the
        # entries a patched config takes so among them, which `_aliased_moved` adds to
        # `linked`: an alias the rewrite writes names a file, which every importer, a
        # copy's own files too, resolves the name to, so it merges or splits no copy
        or links.leads_into([p for p in identity_moved if (root / p).parent in linked])
    )
    return SourcesMoved(moved, by_name)


class _Reach(NamedTuple):
    """The packages configs reach through an alias the rewrite writes or a link
    (`sources_moved_for`): each package, those the compiler resolves itself through a
    link with the keys of the entries it resolves so (None for each, as for one a config
    the rewrite patches takes under suffixes unknown here), the configs the
    rewrite patches that take each, with their options and shape numbers, the module
    suffixes of the configs that take each, the packages a config of unknown suffixes
    takes, those a config with no empty suffix takes, and where the window can move a
    file the compiler tries for each one's own path (`_OwnAt`); each config the rewrite
    patches with the packages a file of it can resolve through a link (`_Links.reaching`)."""

    aliased: dict[Path, tuple[str, Path, dict[str, Any]]]
    linked: dict[Path, frozenset[str] | None]
    patching: dict[Path, list[tuple[frozenset[Path], Any, int]]]
    suffixes: dict[Path, set[str]]
    unknown: set[Path]
    bare: set[Path]
    own_at: _OwnAt


def _aliased_moved(
    root: Path,
    rewrite: Any,
    reach: _Reach,
    at_base: _FilesAtBase,
    touched: frozenset[str],
    relinked: frozenset[str],
) -> bool:
    """Whether a window that adds or deletes `touched`, whose base `at_base` reads, and
    relinks `relinked` moves an alias the rewrite writes or the resolution of a package a
    config reaches through a link (`reach`, `sources_moved_for`)."""
    aliased, linked, suffixes, bare = reach.aliased, reach.linked, reach.suffixes, reach.bare
    patching, unknown, own_at = reach.patching, reach.unknown, reach.own_at
    if relinked and aliased:
        read = _ReadPaths()
        asked: list[Path] = []
        for name, pkg_dir, data in aliased.values():
            sources = rewrite.package_sources(name, pkg_dir, data, read)
            asked += _alias_names(rewrite, sources.values(), suffixes[pkg_dir], pkg_dir in bare)
        if _reads_through(root, relinked, [*read.asked, *asked]):
            return True
    mapped = {
        pkg_dir: (
            rewrite.package_sources(name, pkg_dir, data),
            rewrite.package_sources(name, pkg_dir, data, at_base),
        )
        for name, pkg_dir, data in aliased.values()
    }
    for pkg_dir, takers in patching.items():
        if pkg_dir not in linked and (
            keys := _taken_through_links(rewrite, aliased[pkg_dir], mapped[pkg_dir], takers)
        ):
            linked[pkg_dir] = keys
    reached = [(aliased[pkg_dir], keys) for pkg_dir, keys in linked.items()]
    if reached and _resolution_moved(
        root, rewrite, reached, at_base, touched, relinked, suffixes, unknown, own_at
    ):
        return True
    for _name, pkg_dir, _data in aliased.values():
        sources, at_start = mapped[pkg_dir]
        if sources != at_start:
            return True
        taken = _alias_names(rewrite, sources.values(), suffixes[pkg_dir], pkg_dir in bare)
        if any(path.is_file() != at_base.is_file(path) for path in taken):
            return True
    return False


def _compiled_extends(memo: _ParentReads) -> Callable[[str, Path], Path | None]:
    """How the compiler finds the config an `extends` entry of a config in a directory
    names, for `scip_ts_paths.in_effect`: the one it reads, at the path it reads it at
    (`_extended_files`), a package's `tsconfig` field, `exports` and `typesVersions`
    followed, where a lookup by the entry's path finds a file it does not read. None,
    which leaves the options unknown, where no file the entry can name exists, as in a
    checkout not installed, or where the one it reads is unknown. The entry resolves from
    the directory alone, so a `tsconfig.json` there stands for the config that holds it.
    `memo` keeps what each node_modules gives an entry."""

    def extended(spec: str, directory: Path) -> Path | None:
        found = _extended_files(directory / "tsconfig.json", spec, memo)
        return found[0] if found else None

    return extended


def _named_entries(
    rewrite: Any, package: tuple[str, Path, dict[str, Any]], every_field: bool
) -> list[tuple[tuple[str, Path, dict[str, Any]], frozenset[str] | None]]:
    """The entries the files of `package` import it by with no alias (`_self_named`), as
    `_resolution_moved` reads them: its own, where it has a name, by its `exports` alone
    where it has them, and by its fields too where the resolution may read no `exports`
    (`every_field`: through a link alone, or where the config's options are unknown),
    and its `#` imports, by its `imports`, read as the targets of an `exports` of that
    name. Each by the target's own form alone (each key of
    `scip_ts_paths.export_entries`, of the module `rewrite`), and where every field is
    read, by each entry and form, as for a package another config links (None)."""
    name, pkg_dir, data = package
    # with `exports`, the compiler resolves the name by them alone, its fields aside
    own = data if every_field or data.get("exports") is None else {"exports": data["exports"]}
    fields = [own] if name else []
    if isinstance(imports := data.get("imports"), dict):
        fields.append({"exports": imports})
    return [
        (
            (name, pkg_dir, entry),
            None if every_field else frozenset(key for key, _ in rewrite.export_entries(entry)),
        )
        for entry in fields
    ]


def _emitted(config: Path, pkg_dir: Path, options: Any) -> bool:
    """Whether the config in `config`, with the options `options` in effect
    (`scip_ts_paths.InEffect`, None where unknown), reads the target of an export or a `#`
    import of the package in `pkg_dir` as the source it is emitted from: the compiler
    does so where `outDir` or `declarationDir` is set and the config lies in the package
    (`tryLoadInputFileForPath`), from a source root this check does not compute
    (`_emitted_moved`). The directories compare as text, as `_self_named` compares them,
    without building each one's parents."""
    inside = str(config) == str(pkg_dir) or str(config).startswith(f"{pkg_dir}{os.sep}")
    return inside and (options is None or options.emits)


def _references(config: Path) -> list[Path]:
    """The configs the `references` of the config file `config` name
    (`_referenced_configs`); none where it does not exist or cannot be read."""
    if not config.is_file():
        return []
    try:
        return _referenced_configs(config, load_tsconfig(config))
    except (OSError, ValueError):
        return []


# the extensions the compiler reads off a file's name to put a module suffix before
_SUFFIXED_EXT = re.compile(r"\.d\.[mc]?ts$|\.[mc]?[jt]s$|\.[jt]sx$|\.json$")


def _suffixed(paths: Iterable[Path], suffixes: Iterable[str]) -> list[Path]:
    """Each name the compiler tries for one of the files `paths` under the `moduleSuffixes`
    `suffixes` of the config that imports it: the suffix between the file's name and its
    extension, `src/index.native.ts` for `src/index.ts` under `.native`. The compiler
    joins the two as text, so a suffix `/native` names `src/index/native.ts`."""
    out: list[Path] = []
    for path in paths:
        ext = found.group(0) if (found := _SUFFIXED_EXT.search(path.name)) else ""
        stem = path.name[: len(path.name) - len(ext)]
        out += [Path(f"{path.parent}/{stem}{suffix}{ext}") for suffix in sorted(suffixes)]
    return out


def _extensionless(root: Path, own: Path) -> str:
    """The `root`-relative path the compiler joins a module suffix to as text where it
    reads a package's own path `own` as a file, `<nm>/<name>` in a `node_modules`
    (`_OwnAt`) such as `node_modules/@x/chart.js`: `own` in the real path of its
    directory, less a known extension (`_SUFFIXED_EXT`), or else less the text from the
    last dot of its name, which it reads as one. Through a scope directory linked to
    `packages/`, that is `packages/lib` for `@x/lib`, which takes `packages/lib.native.ts`
    under `.native`, `packages/chart` for `@x/chart.js`, and `packages/lib` for
    `@x/lib.v2`, whose declaration it tries as `packages/lib.d.v2.ts` (tsc 5.9.3)."""
    return os.path.relpath(os.path.join(os.path.realpath(own.parent), _stem(own.name)), root)


def _stem(name: str) -> str:
    """The file name `name` less a known extension (`_SUFFIXED_EXT`), or else less the text
    from its last dot, which the compiler reads as one: `chart` for `chart.js`, `lib` for
    `lib.v2`, the text every name it tries for the path as a file begins with, a module
    suffix or a declaration's `.d` after it, `lib.d.v2-native.ts` for `lib.v2` under
    `-native` (tsc 5.9.3). For a name that begins with its only dot it is empty."""
    if found := _SUFFIXED_EXT.search(name):
        return name[: found.start()]
    return name[: name.rfind(".")] if "." in name else name


# the module suffixes a config tries, None where unknown, whether it reads an export's
# output path as its source (`_emitted`), and whether it reaches the package through a link
# alone, not by its own name
_Tries = tuple[frozenset[str] | None, bool, bool]


def _named_moving(
    root: Path,
    rewrite: Any,
    named: dict[Path, tuple[tuple[str, Path, dict[str, Any]], dict[_Tries, set[str]]]],
    window: tuple[_FilesAtBase, frozenset[str], frozenset[str]],
    linked: Collection[Path],
    own_at: _OwnAt,
) -> list[tuple[tuple[str, Path, dict[str, Any]], set[str]]]:
    """Each package of `named`, with the projects of the configs that reach it by its own
    name under one `_Tries`, whose import of it the `window` moves (`_named_moved`), a
    link leading back to it where it is one of `linked`, its own path read where `own_at`
    says the window can move a file it takes (`_OwnAt`). For configs that read an output
    path as their source (`_emitted`) the check reads what it reads for those that do
    not, and more: where it finds no move for the first, there is none for the second
    under the same suffixes and the same reach, so the first are read first. A package
    every config of a project may reach, where its `include` is unknown
    (`_included_elsewhere`), then costs one check where nothing moves."""
    moving = []
    for pkg, tries in named.values():
        still: set[tuple[frozenset[str] | None, bool]] = set()
        for how in sorted(tries, key=lambda how: not how[1]):
            tried, emitted, by_link = how
            if (tried, by_link) in still:
                continue
            if _named_moved(root, rewrite, pkg, how, window, pkg[1] in linked, own_at):
                moving.append((pkg, tries[how]))
            elif emitted:
                still.add((tried, by_link))
    return moving


def _named_moved(
    root: Path,
    rewrite: Any,
    package: tuple[str, Path, dict[str, Any]],
    how: _Tries,
    window: tuple[_FilesAtBase, frozenset[str], frozenset[str]],
    linked: bool,
    own_at: _OwnAt,
) -> bool:
    """Whether a `window`, the base it reads (`_FilesAtBase`), the paths it adds or deletes
    and those it relinks, moves an import the files of `package` make by its own name, or
    by a `#` import (`_named_entries`), under configs that try the module suffixes, read
    output paths and reach the package as `how` says (`_Tries`): by each entry's target as
    written, through a link by every form (`_resolution_moved`), the package's own path
    read where `own_at` says the window can move a file it takes (`_OwnAt`), and where
    they read an output path as its source, by its file name (`_emitted_moved`). Where the
    suffixes are unknown (None), a module whose name starts with an entry's file name less
    its extension counts too, as the compiler puts a suffix between the two (`_suffixed`),
    and an entry whose file name is all extension, or `.` before one, as for a `main` `.`,
    which names the package's own directory, takes any module of its directory. Where the
    suffixes are unknown and a link leads back to the package (`linked`), the package
    counts as one a config of unknown suffixes takes (`_resolution_moved`): any module
    below it, or whose path starts with its own path at a `node_modules` less its
    extension (`_extensionless`), or below a directory a link in it leads to or at the
    file one leads to, and a link the window changes below it, on the way to it or at a
    path that starts so. Through the link the compiler tries the package's own path as a
    file before its directory, a suffix after it, so `/native` takes `native.ts` in the
    package and `/x/native` `x/native.ts`, whatever its fields name."""
    tried, emitted, by_link = how
    at_base, touched, relinked = window
    # a config whose options are unknown may read no `exports`, as Node10 through a link
    entries = _named_entries(rewrite, package, by_link or tried is None)
    suffixes = {package[1]: {"", *(tried or ())}}
    unknown = {package[1]} if linked and tried is None else set()
    if _resolution_moved(
        root, rewrite, entries, at_base, touched, relinked, suffixes, unknown, own_at
    ):
        return True
    if emitted and _emitted_moved(root, rewrite, entries, touched, tried):
        return True
    if tried is not None:
        return False
    stems: set[str] = set()
    for (_name, pkg_dir, data), keys in entries:
        # the own path aside, which counts through `_resolution_moved` above (`linked`)
        files, _roots = rewrite.resolution_candidates(
            pkg_dir, data, at_base, keys, roots=False, own_path=False
        )
        for path in files:
            ext = found.group(0) if (found := _SUFFIXED_EXT.search(path.name)) else ""
            if (stem := path.name[: len(path.name) - len(ext)]) not in ("", "."):
                stems |= _reported_names(path.with_name(stem), root, root)
            else:
                stems |= {_prefix(n) for n in _reported_names(path.parent, root, root)}
    modules = [p for p in touched if p.endswith(rewrite.RESOLVED_EXTS)]
    return any(module.startswith(stem) for module in modules for stem in stems)


def _emitted_moved(
    root: Path,
    rewrite: Any,
    entries: list[tuple[tuple[str, Path, dict[str, Any]], frozenset[str] | None]],
    touched: frozenset[str],
    tried: frozenset[str] | None,
) -> bool:
    """Whether the window adds or deletes, in the package of `entries` (`_named_entries`), a
    module an import of one of them can take where its config reads an output path as the
    source it is emitted from (`_emitted`). The compiler takes the target's path below the
    config's `outDir` or `declarationDir` below the root of the sources, which this check
    does not compute, so a module whose path ends with the target's file name, less its
    extension, and one of the suffixes `tried` counts wherever it lies in the package
    (where they are unknown, one whose path holds that name), and any module of it for a
    pattern target."""
    for (_name, pkg_dir, data), _keys in entries:
        inside = _prefix(os.path.relpath(pkg_dir, root))
        modules = [
            "/" + _SUFFIXED_EXT.sub("", m)
            for m in touched
            if m.startswith(inside) and m.endswith(rewrite.RESOLVED_EXTS)
        ]
        for _key, target in rewrite.export_entries(data):
            for leaf in rewrite.leaves(target):
                if "*" in leaf:
                    if modules:
                        return True
                    continue
                name = "/" + _SUFFIXED_EXT.sub("", os.path.basename(leaf))
                if any(
                    name in module
                    if tried is None
                    else any(module.endswith(name + suffix) for suffix in tried | {""})
                    for module in modules
                ):
                    return True
    return False


def _naming_themselves(
    root: Path,
    rewrite: Any,
    packages: list[tuple[str, Path, dict[str, Any]]],
    scopes: list[tuple[str, Path, dict[str, Any]]],
    linked: Collection[Path] = (),
) -> set[Path]:
    """The directories of `packages` one of whose own tracked sources (`is_typescript_path`)
    holds a literal whose value begins with the package's name, or with `#` where it has
    `imports`: the files that can import it by its own name (`_self_named`). A source
    counts where the package is the nearest scope above it of `scopes`
    (`scip_ts_paths.owner`, of the module `rewrite`), and anywhere in a package of
    `linked`, one a link leads back to, through which a source whose nearest
    `package.json` is another imports it. A literal's escapes spell its characters as the
    compiler reads them (`_literal_value`), anywhere in it. One `git grep` of the checkout
    `root` reads each name after a quote and each literal holding a backslash
    (`_own_name_pattern`), binary files as text, each directory as a literal path and the
    output as written, whatever the user's git config sets (`_GREP_AS_WRITTEN`). A
    name in a comment, one that begins another package's, or one a literal begins to
    spell where the grep's text of it ends inside an escape or at a line continuation,
    counts too, and a source with a line that begins with a UTF-16 byte order mark, as
    one the compiler decodes as UTF-16 does, names each of `packages`, as the grep's
    pattern spells UTF-8 text alone (`_UTF16_MARKED`), which rebuilds more, never less."""
    specs: dict[str, set[Path]] = {}
    for name, pkg_dir, data in packages:
        imports = ["#"] if isinstance(data.get("imports"), dict) else []
        for spec in [*([name] if name else []), *imports]:
            specs.setdefault(spec, set()).add(pkg_dir)
    if not specs:
        return set()
    tops = sorted({os.path.relpath(pkg_dir, root) for _name, pkg_dir, _data in packages})
    pattern = _own_name_pattern(specs)
    proc = subprocess.run(
        ["git", "-C", str(root), "--literal-pathspecs", "grep", "-a", "-o", "-z", "-E", "-f", "-"]
        + _GREP_AS_WRITTEN
        + ["--", *tops],
        input=pattern.encode() + _UTF16_MARKED,
        capture_output=True,
        check=False,
        env={**os.environ, "LC_ALL": "C"},  # each byte a character, UTF-8 or not
    )
    if proc.returncode not in (0, 1):  # 1: no file names any
        raise subprocess.CalledProcessError(proc.returncode, proc.args, proc.stdout, proc.stderr)
    longest = max(map(len, specs))
    # a name the grep's text of a literal can end inside, at a quote or a line's end, counts
    # where the value begins it
    odd = [spec for spec in specs if not _ODD.isdisjoint(spec)]
    held: dict[str, set[Path]] = {}  # the packages each source names
    for path, text in _grep_matches(proc.stdout):
        if not is_typescript_path(path):  # a source that can import, not its `package.json`
            continue
        if text in _UTF16_MARKS:
            held.setdefault(path, set()).update(d for dirs in specs.values() for d in dirs)
            continue
        value, cut = _literal_value(text)
        hits = {value[:n] for n in range(1, min(len(value), longest) + 1)} & specs.keys()
        hits |= {spec for spec in (specs if cut else odd) if spec.startswith(value)}
        if hits:
            held.setdefault(path, set()).update(d for spec in hits for d in specs[spec])
    found: set[Path] = set()
    owners: dict[Path, Path | None] = {}  # the nearest scope of each directory, read once
    for path, dirs in held.items():
        if dirs - found:
            source = root / path
            if source.parent not in owners:
                owners[source.parent] = rewrite.owner(source.parent, scopes)
            scope = owners[source.parent]
            found |= {
                d
                for d in dirs
                if d == scope or (d in linked and str(source).startswith(f"{d}{os.sep}"))
            }
    return found


def _own_name_pattern(specs: Iterable[str]) -> str:
    """The expression `_naming_themselves` greps for: after a quote, one of the names
    `specs` or a backslash before the next quote (`_ESCAPED_LITERAL`), then the rest of
    the literal up to a quote of any kind or the line's end. Each match runs on there
    whichever alternative it takes, so its text does not hang on the engine, which can
    take the longest match, as git's does, or the first alternative that matches. A match
    holds no quote but its first, so it never takes in the quote of a later literal, and
    the scan, which goes on after each match, starts one at each literal that can spell a
    name."""
    # one alternation, which git matches in one pass over each file where it reads several
    # patterns one after another; no line holds a newline, so a name spells its first line
    names = [_ERE_SPECIAL.sub(r"\\\g<0>", spec.partition("\n")[0]) for spec in sorted(specs)]
    return f"[{_QUOTES}]({'|'.join([*names, _ESCAPED_LITERAL])})[^{_QUOTES}]*"


# what `git grep` writes as it is, whatever the user's config sets: no colour, no line or
# column, each path from the directory it runs in; `-E` sets the pattern type itself
_GREP_AS_WRITTEN = ["--no-color", "--no-line-number", "--no-column", "--no-full-name"]
# the alternative `_naming_themselves` adds to its pattern's: a UTF-16 byte order mark,
# little- or big-endian, at a line's start, as the first line of a source the compiler
# decodes as UTF-16 begins (`sys.readFile`, as `scip_ts_paths.decoded` reads a config)
_UTF16_MARKED = b"|^(\xff\xfe|\xfe\xff)"
# the text of such a match, as `_grep_matches` reads it
_UTF16_MARKS = frozenset(map(os.fsdecode, (b"\xff\xfe", b"\xfe\xff")))
# the quotes a string literal opens with, a template's among them
_QUOTES = "\"'`"
# the characters of a name the grep's text of a literal ends at
_ODD = frozenset(f"{_QUOTES}\n")
# what `git grep -E` reads as more than the character itself
_ERE_SPECIAL = re.compile(r"[.\[\](){}*+?^$|\\]")
# after a quote, the text of a literal up to a backslash: one whose escapes can spell a name
_ESCAPED_LITERAL = f"[^{_QUOTES}]*\\\\"
# an escape, as the compiler's scanner reads one in a string or a template
# (`scanEscapeSequence`): a code point, a legacy octal escape, a line continuation, which
# stands for nothing, or a character; none (no group) for a `u` or `x` that begins no
# escape, or a backslash that ends the text. Also a template's `${`.
_ESCAPE = re.compile(
    r"\\(?:u\{(?P<braced>[0-9A-Fa-f]+)\}|u(?P<code>[0-9A-Fa-f]{4})|x(?P<hex>[0-9A-Fa-f]{2})"
    r"|(?P<octal>[0-3][0-7]{0,2}|[4-7][0-7]?)|(?P<gone>\r\n?|[\n\u2028\u2029])|(?P<char>[^ux])|)"
    r"|\$\{"
)
_SINGLE_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r"}


def _literal_value(text: str) -> tuple[str, bool]:
    """The value of the literal `text` opens with its quote, as the compiler reads its
    escapes (`_ESCAPE`), each JavaScript surrogate pair one character, and whether the
    text can end inside it at a character other than a quote or a line's end: an escape
    at its end a longer text could lengthen, a line continuation or a backslash there, or
    a backslash that begins no escape. A template's value ends at its first `${`: one
    with a substitution names no module."""
    quote, parts, at = text[0], [], 1
    cut = False
    for found in _ESCAPE.finditer(text, 1):
        parts.append(text[at : found.start()])
        at = found.end()
        kind = found.lastgroup
        if found.group() == "${":
            if quote == "`":
                break
            parts.append("${")
        elif kind is None or (kind in ("octal", "gone") and at == len(text)):
            cut = True
            break
        elif kind == "octal":
            parts.append(chr(int(found["octal"], 8)))
        elif kind == "char":
            parts.append(_SINGLE_ESCAPES.get(found["char"], found["char"]))
        elif kind != "gone":
            if (code := int(found[kind], 16)) > 0x10FFFF:
                cut = True
                break
            parts.append(chr(code))
    else:
        parts.append(text[at:])
    value = "".join(parts).encode("utf-16-le", "surrogatepass")
    return value.decode("utf-16-le", "surrogatepass"), cut


def _grep_matches(out: bytes) -> Iterator[tuple[str, str]]:
    """Each path and match `git grep -o -z` writes in `out`, each as `<path>\\0<match>\\n`:
    no path holds a NUL and no match a newline, while a path can hold a newline and the
    match of a file read as text a NUL. Each read as `_added_at` reads git's bytes."""
    at = 0
    while (nul := out.find(b"\0", at)) >= 0:
        end = out.find(b"\n", nul)
        end = len(out) if end < 0 else end
        yield os.fsdecode(out[at:nul]), os.fsdecode(out[nul + 1 : end])
        at = end + 1


def _self_named(
    config: Path, own: Path | None, packages: list[tuple[str, Path, dict[str, Any]]]
) -> list[tuple[str, Path, dict[str, Any]]]:
    """The packages of `packages`, each with `exports` or `imports`, a file of the config in
    `config` can import by the package's own name, or by a `#` import, with no link: the
    compiler resolves the name of the package whose `package.json` is the nearest above
    the importing file by its `exports` (`loadModuleFromSelfNameReference`), after an
    alias in effect and before a link, and a `#` import by its `imports`, under the
    resolutions that read them (`InEffect.package_scoped`). So the innermost package
    holding the config (`own`), and each inside the config's directory, where a file of
    the project can be."""
    top = f"{config}{os.sep}"
    return [pkg for pkg in packages if pkg[1] == own or str(pkg[1]).startswith(top)]


def _fielded(pkg: tuple[str, Path, dict[str, Any]]) -> bool:
    """Whether the files of the package scope `pkg` can import it by its own name, by its
    `exports`, or by a `#` import, by its `imports`, which needs no name (`_self_named`)."""
    name, _pkg_dir, data = pkg
    return (bool(name) and data.get("exports") is not None) or isinstance(data.get("imports"), dict)


def _included_elsewhere(
    config: Path, config_file: Path, root: Path, memo: _ParentReads
) -> list[Path]:
    """The directories outside `config`, the directory of the config file `config_file`,
    that the `include` and `files` the compiler reads for the config name
    (`_file_specs`, `_spec_path`), and those inside it below a dot-directory: each
    `include` entry up to the directory before its first wildcard, the directory of each
    `files` entry. A file of the project can lie there, or in a dot-directory below
    there, as below `config` (`_DotWalks`), import the package that holds it by its own
    name (`_self_named`), and import a package through a link in or above its directory
    (`_Links.reaching`); a dot-directory inside `config` can be reached through a link,
    which the walk of the checkout does not follow. Where those are unknown, as where a
    config of the `extends` chain cannot be read, or one is no list, the checkout `root`,
    which holds every package scope. Nothing for a config file that does not exist, such
    as the one the harness generates, which includes its own directory alone."""
    if not config_file.is_file():
        return []
    specs = _file_specs(config_file, frozenset({config_file}), memo)
    if specs is None or not all(isinstance(entries, list) for entries, _ in specs.values()):
        return [root]
    named: set[Path] = set()
    for key, (entries, declared) in specs.items():
        for entry in (e for e in entries if isinstance(e, str)):
            named.add(_spec_directory(key, entry, declared, config))
    top = f"{config}{os.sep}"
    return sorted(
        d for d in named if d != config and (not str(d).startswith(top) or _hidden(config, d))
    )


def _hidden(top: Path, directory: Path) -> bool:
    """Whether `directory`, below `top`, lies below a dot-directory under it."""
    return any(part.startswith(".") for part in directory.relative_to(top).parts)


# the characters that begin a wildcard in an `include` entry, as the compiler reads its
# base path (`getIncludeBasePath`, `wildcardCharCodes`): `*` and `?`, a `[` or `{` being
# part of a name there (tsc 5.9.3 lists `x/[id]/a.ts` for `x/[id]/**/*`)
_WILDCARD = re.compile(r"[*?]")

# the options that name a project's files, which a config's `extends` chain passes on
_FILE_SPECS = ("include", "files")

# the template an `include` or `files` entry starts with to resolve from the config built
_CONFIG_DIR = "${configDir}"


def _file_specs(
    config_file: Path,
    seen: frozenset[Path],
    memo: _ParentReads,
    at_base: _BaseConfigs | None = None,
) -> dict[str, tuple[Any, Path]] | None:
    """The `include` and `files` the compiler reads for the config file `config_file`, each
    with the directory of the config that sets it, which its entries resolve from
    (`_spec_path`): the config's own where it sets one, else the one the last of its
    `extends` entries that passes one on gives it, that config's own or one it inherits
    (`applyExtendedConfig`). The compiler takes a value JavaScript reads as true, an empty
    list among them. A config of `seen`, those of the chain so far, met again passes
    nothing on, as the compiler's resolution stack skips it, nor does an entry that names
    no file (`_extended_files`, each node_modules read once for all of one check's configs
    into `memo`). None where the config, or one its chain reads while an option is unset,
    cannot be read, or where the file an entry names is unknown. With `at_base`, the configs
    are those a window's base holds (`_BaseConfigs`), each read there as each entry's file
    is found there."""
    if at_base is not None:
        if (data := at_base.data(config_file)) is None:
            return None
    else:
        try:
            data = load_tsconfig(config_file)
        except (OSError, ValueError):
            return None
    own = {key: (data[key], config_file.parent) for key in _FILE_SPECS if _truthy(data.get(key))}
    if len(own) == len(_FILE_SPECS):
        return own
    found: dict[str, tuple[Any, Path]] = {}
    for spec in _extends_entries(data):
        targets = (
            _extended_files(config_file, spec, memo)
            if at_base is None
            else at_base.extended(config_file, spec)
        )
        if targets is None:
            return None
        for target in targets:
            if target not in seen:
                inherited = _file_specs(target, seen | {target}, memo, at_base)
                if inherited is None:
                    return None
                found |= inherited
    return found | own


def _truthy(value: object) -> bool:
    """Whether JavaScript reads the JSON value `value` as true: any but null, false, 0 and
    the empty string."""
    return value not in (None, 0, "")


def _extended_files(config: Path, spec: str, memo: _ParentReads) -> list[Path] | None:
    """The config the compiler reads for the `extends` entry `spec` of `config`, at the path
    it reads it at (`_extended_place`, `_read_at`), or none where no file the entry can
    name exists (`_extends_candidates`), as in a checkout whose packages are not
    installed, and the compiler extends nothing. None where it is unknown, as where the
    entry can resolve through a bare `imports` target (`_unfollowed`)."""
    if _unfollowed(config, spec):
        return None
    candidates, in_place = _extends_candidates(config, spec, memo=memo)
    if not any(os.path.isfile(path) for path in candidates):
        return []
    if (place := _extended_place(config, spec, memo)) is None:
        return None
    return [_read_at(place[0], linked=place[1] > in_place)]


def _spec_path(entry: str, declared: Path, config: Path) -> tuple[Path, str]:
    """The directory an `include` or `files` entry resolves from, and the entry, a
    backslash in it a `/` and its `..` segments resolved, as the compiler reads it before
    it looks for a wildcard: `config`, the directory of the config built, for an entry
    that starts with `${configDir}` in any case, with that text, as written, read as `./`
    (`getSubstitutedPathWithConfigDirTemplate`); else `declared`, the directory of the
    config that sets it, which a rooted entry leaves as it is."""
    entry = entry.replace("\\", "/")
    if entry[: len(_CONFIG_DIR)].lower() == _CONFIG_DIR.lower():
        return config, os.path.normpath(entry.replace(_CONFIG_DIR, "./", 1))
    return declared, os.path.normpath(entry)


def _spec_directory(key: str, entry: str, declared: Path, config: Path) -> Path:
    """The directory an `include` or `files` entry names files in or below, as `_spec_path`
    resolves it: a `files` entry's own directory, an `include` entry up to the directory
    before its first wildcard (`_WILDCARD`)."""
    directory, path = _spec_path(entry, declared, config)
    if key == "files":
        path = os.path.dirname(path)
    elif (head := _WILDCARD.split(path, maxsplit=1)[0]) != path:
        path = os.path.dirname(head)
    return Path(os.path.normpath(directory / path))


def _taken_through_links(
    rewrite: Any,
    package: tuple[str, Path, dict[str, Any]],
    mapped: tuple[dict[str, Path], dict[str, Path]],
    takers: list[tuple[frozenset[Path], Any, int]],
) -> frozenset[str]:
    """The keys of the entries of `package` (`_entry_keys`, `.` among them, of the module
    `rewrite`), which `mapped` maps at the head and at the base of a window
    (`package_sources`), that one of `takers`, the packages a file of it can resolve
    through a link (`_Links.reaching`), the options in effect and the number of the alias
    keys and suffixes of each config the rewrite patches that takes it, resolves through
    a link (`_through_link`) that leads it there. Configs whose alias keys and suffixes
    match share one `_through_link` answer; one whose answer adds no key to those counted
    needs no look at what it reaches."""
    name, pkg_dir, data = package
    every = set(_entry_keys(rewrite, data))
    found: dict[int, frozenset[str]] = {}
    keys: set[str] = set()
    for reaching, options, shape in takers:
        if shape not in found:
            found[shape] = _through_link(rewrite, name, data, *mapped, options)
        if found[shape] - keys and pkg_dir in reaching:
            keys |= found[shape]
            if keys >= every:
                break
    return frozenset(keys)


def _through_link(
    rewrite: Any,
    name: str,
    data: dict[str, Any],
    head: dict[str, Path],
    base: dict[str, Path],
    options: Any,
) -> frozenset[str]:
    """The keys of the entries of the package `name`, whose `package.json` holds `data`
    (`scip_ts_paths.export_entries`, of the module `rewrite`), that a config the rewrite
    patches, with the options `options` in effect (`scip_ts_paths.InEffect`), can resolve
    through a link in a window that maps the package to `head` at its head and to `base`
    at its base (`package_sources`): each pattern key, as the rewrite maps no subpath
    below an entry it lists; each other key it maps no source for at an end, `.` among
    them where `exports` lists subpaths alone (`_entry_keys`); each key an
    alias in effect for the config takes, its own or one its `extends` chain gives it
    (`InEffect.takes`), which the rewrite leaves as it is, and which is not resolved
    here, so it counts whether it finds a file or not; and each key whose alias names a
    file no module suffix of the config finds at the head (`_suffixed`), as where they
    hold no empty entry. The compiler then tries that name with each extension it adds
    before it goes on to the link; a file of those names the window adds or deletes moves
    the alias itself (`sources_moved`, `_each_extension`). The compiler resolves an import
    of such an entry through a link once the alias finds no file, as it does with no
    alias, and any other through the alias, before a link."""
    both = head.keys() & base.keys()
    keys: set[str] = set()
    for key in _entry_keys(rewrite, data):
        spec = name if key == "." else name + key[1:]
        if (
            "*" in key
            or spec not in both
            or options.takes(spec)
            or (
                "" not in options.tried
                and not any(path.is_file() for path in _suffixed([head[spec]], options.tried))
            )
        ):
            keys.add(key)
    return frozenset(keys)


def _entry_keys(rewrite: Any, data: dict[str, Any]) -> list[str]:
    """The keys of the entries of a package whose `package.json` holds `data`
    (`scip_ts_paths.export_entries`, of the module `rewrite`), and `.` where its `exports`
    lists subpaths alone: Node10 and `bundler` with `resolvePackageJsonExports: false`,
    which read no `exports`, resolve the bare name through a link all the same, by the
    package's own path as a file, its `types`, `main` and `index`
    (`resolution_candidates`), while the rewrite maps it to no source (`package_sources`).
    Under a resolution that reads `exports` the bare name then finds no file at either
    end; counting it there rebuilds more, never less. A subpath no entry names, which the
    compiler resolves by path, under Node10, under `bundler` with
    `resolvePackageJsonExports: false`, or for a package with no `exports`, is no key
    here: the check reads no import of one."""
    return list(dict.fromkeys([".", *(key for key, _target in rewrite.export_entries(data))]))


def _alias_names(
    rewrite: Any, sources: Iterable[Path], suffixes: Iterable[str], bare: bool
) -> list[Path]:
    """Each name the compiler tries for the files `sources` aliases name: under each
    module suffix of a config that takes them (`suffixes`, `_suffixed`), and where one of
    those configs sets suffixes with no empty entry (`bare`), with each extension it adds
    (`_each_extension`, `scip_ts_paths.RESOLVED_EXTS` of the module `rewrite`)."""
    names = list(sources)
    if bare:
        names += _each_extension(names, rewrite.RESOLVED_EXTS)
    return _suffixed(names, suffixes)


def _each_extension(paths: Iterable[Path], exts: Iterable[str]) -> list[Path]:
    """Each of `paths` with each of the extensions `exts` in place of its own
    (`_SUFFIXED_EXT`), and after its whole name: where no module suffix finds the file an
    alias names, the compiler tries its name with each extension it adds
    (`tryAddingExtensions`), `src/index.tsx` and `src/index.d.ts` for `src/index.ts`, and
    the whole name with each, `src/index.ts.ts`, before a link. It passes over the whole
    name only for an ES module under `node16` or `nodenext`; naming it for every importer
    rebuilds more, never less."""
    exts = tuple(exts)
    out: list[Path] = []
    for path in paths:
        own = found.group(0) if (found := _SUFFIXED_EXT.search(path.name)) else ""
        stem = path.name[: len(path.name) - len(own)]
        out += [Path(f"{path.parent}/{stem}{ext}") for ext in exts]
        out += [Path(f"{path}{ext}") for ext in exts]
    return out


def _resolution_moved(
    root: Path,
    rewrite: Any,
    packages: Iterable[tuple[tuple[str, Path, dict[str, Any]], frozenset[str] | None]],
    at_base: _FilesAtBase,
    touched: frozenset[str],
    relinked: frozenset[str],
    suffixes: dict[Path, set[str]],
    unknown: set[Path],
    own_at: _OwnAt,
) -> bool:
    """Whether a window moves an import the compiler resolves to an entry of one of
    `packages` with no alias.

    The window adds or deletes `touched` and relinks `relinked`. Each package comes with
    the keys of the entries it resolves so, or None for each. The check reads the files the
    compiler can take for each entry and the directories a pattern target's entries lie
    in, at the base or the head (`scip_ts_paths.resolution_candidates`, of the module
    `rewrite`), the package's own path at each `<nm>/<name>` where the window can move a
    file it takes (`_OwnAt.moving`). The import moves where:

    - a file it can take is one the base lacks, or holds and the checkout does not: under
      any condition, the importing file's or another's, a declaration beside the file a
      target names, or where `typesVersions` sends it, under each module suffix of a config
      that takes the package (`suffixes`, `_suffixed`);
    - a link the window changes lies on the way to such a file;
    - the window adds or deletes a module below such a directory, or below a package a
      config whose suffixes are unknown takes (`unknown`);
    - the path of a module the window adds or deletes, or of a link it changes, starts with
      such a package's own path at a `node_modules` (`_OwnAt.opened`) less its extension,
      as the compiler joins a suffix to that as text (`_extensionless`; for `packages/lib`
      a module in `packages/lib2/` counts too, which rebuilds more, never less);
    - the window adds or deletes a module below a directory a link in one of those
      directories and packages leads to, or at the file such a link leads to
      (`_linked_below`), walked only where none of them is the checkout's root, which
      holds every module.

    The rewrite's one target per export (`package_sources`) leaves out the others a
    consumer can take."""
    files: list[Path] = []
    roots: list[Path] = []
    # the paths of the packages of unknown suffixes as the compiler joins one to them as
    # text, each less its extension (`_extensionless`)
    beside: list[str] = []
    for (name, pkg_dir, data), keys in packages:
        # `_own_paths` reads the paths in node_modules for `.` alone
        own = keys is None or "." in keys
        at = own_at.moving(name, pkg_dir, suffixes[pkg_dir]) if own else ()
        got, below = rewrite.resolution_candidates(pkg_dir, data, at_base, keys, reached_at=at)
        files += _suffixed(got, suffixes[pkg_dir])
        roots += below
        if pkg_dir in unknown:
            roots.append(pkg_dir)
            beside += [_extensionless(root, own) for own in own_at.opened(name, pkg_dir)]
    if relinked and _reads_through(root, relinked, [*files, *roots]):
        return True
    if any(path.is_file() != at_base.is_file(path) for path in files):
        return True
    modules = [p for p in touched if p.endswith(rewrite.RESOLVED_EXTS)]
    if any(p.startswith(start) for p in [*modules, *relinked] for start in beside):
        return True
    names = {name for path in roots for name in _reported_names(path, root, root)}
    if modules and "." not in names:
        names |= _linked_below(root, roots)
    return any(p == n or p.startswith(_prefix(n)) for p in modules for n in names)


# a surrogate code point, which a Python string holds alone where the JSON it was read from
# escapes one with no partner
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _spells_a_path(text: str) -> bool:
    """Whether the file system can hold a path `text` spells: one with a NUL, or a lone
    surrogate its encoding cannot spell (`os.fsencode`), names no file."""
    try:
        return b"\0" not in os.fsencode(text)
    except UnicodeEncodeError:
        return False


def _climbing(data: dict[str, Any]) -> list[str]:
    """The targets of a manifest's `types`, `typings`, `main` and `typesVersions` entries
    that climb out of its directory, or name a rooted path: those a link to the package,
    or to a copy of it, can lead the compiler past it by (`_Links._led_on`), each as Node
    writes it to the file system, a lone surrogate as U+FFFD: `../\\ud800/x.d.ts` names
    `../\ufffd/x.d.ts`. One that holds a NUL, which Node refuses, names no file."""
    targets: list[object] = [data.get(field) for field in ("types", "typings", "main")]
    versions = data.get("typesVersions")
    for paths in versions.values() if isinstance(versions, dict) else ():
        for listed in paths.values() if isinstance(paths, dict) else ():
            targets += listed if isinstance(listed, list) else []
    return [
        written
        for target in targets
        if isinstance(target, str)
        and "\0" not in target
        and (written := _LONE_SURROGATE.sub("\ufffd", target.replace("\\", "/")))
        and (os.path.isabs(written) or os.path.normpath(written).split("/")[0] == "..")
    ]


def _linked_below(root: Path, tops: Iterable[Path]) -> set[str]:
    """The `root`-relative names a link below one of `tops`, or below the directory such a
    link leads to, resolves through (`_reported_names`), the path it leads to among them,
    outside node_modules and `.git`, which holds no file of the checkout: a module the
    window adds there lies below the top as the compiler reads it, and so did one it
    deletes there at the base, where the head holds no directory at the link's target and
    the walk lists the link, which leads nowhere, among the files. A link whose name, or a
    directory's on the way to it, begins with a dot counts as any other, as the compiler
    resolves an import through it. A link to a file names that file, so a module the
    window adds or deletes at it counts too (`_resolution_moved`)."""
    names: set[str] = set()
    seen: set[Path] = set()
    todo = [Path(os.path.realpath(top)) for top in tops]
    while todo:
        if (top := todo.pop()) in seen or not top.is_relative_to(root):
            continue
        seen.add(top)
        for at, dirs, files in os.walk(top):
            dirs[:] = [d for d in dirs if d not in ("node_modules", ".git")]
            entries = (Path(at, n) for n in [*dirs, *files])
            for link in (p for p in entries if os.path.islink(p)):
                names |= _reported_names(link, root, root)
                todo.append(Path(os.path.realpath(link)))
    return names


class _Behind(NamedTuple):
    """Where the names `_Links.copied` reads lead in the `node_modules` the check reads
    (`_Links._behind`):

    - `ends`: the real path of each entry there, or in a scope directory there, `@types`
      among them, at a name the compiler can take for a package's own path, or its
      types', that no entry of the package's there reads (`_Links._unread`);
    - `places`: the real path of each such `node_modules`, and of each scope directory
      there that is a link, with each scope it holds, `""` for the `node_modules`, and one
      path it is read at: every one of a real path lists the same entries, which lead to
      the same places, so many links to one `packages/` cost one read of each path a
      window adds there;
    - `copies`: of those entries, each at a package's whole name, or its types', by the
      path it is read at, with its real path: a copy, a link below which, or a field of
      whose manifest, can lead the compiler on (`_Links._led_on`)."""

    ends: set[str]
    places: dict[str, dict[str, str]]
    copies: dict[str, str]


class _EmptyAt(dict[tuple[str, str], bool]):
    """For the directory that holds a `node_modules` and a name in it, whether its listing
    (`_listed`) lacks the name and no path of the window (`touched`) lies below its real
    path, read once a window (`_Links._landing`)."""

    def __init__(self, links: _Links, touched: frozenset[str]) -> None:
        super().__init__()
        self.links, self.touched = links, touched
        self.ancestors: set[str] | None = None

    def __missing__(self, key: tuple[str, str]) -> bool:
        parent, name = key
        modules = f"{parent}{os.sep}node_modules"
        if (listed := _listed(modules, self.links.held)) is None or name in listed:
            self[key] = False
            return False
        if self.ancestors is None:
            root = self.links.root
            self.ancestors = {
                os.path.join(root, d) for p in self.touched for d in _directories([p])
            }
        found = self[key] = self.links._directory(modules) not in self.ancestors
        return found


class _Links:
    """The packages of the checkout a `node_modules` leads to by their names, each
    directory's read once (`at`): a `node_modules/<name>` that resolves to the directory of
    the package with that name. The compiler resolves a file's import of a package's name
    with no `paths` alias through the `node_modules` of the file's own directory or of one
    above it, up to the checkout `root`. A nearer entry can take the import first, as one
    that holds the package's types does, and so can a file at the package's own path in a
    nearer `node_modules`, which the compiler tries in each, whether it lists the name or
    not (`_OwnAt`), while it passes over one that holds neither; reading every entry on
    the way up rebuilds more, never less. `linking` is each directory the walk of the
    package scopes found a `node_modules` in (`scip_ts_paths.package_tree`), one of which
    a file of a config can lie below (`within`), and `dots` those below a dot-directory,
    which that walk passes over (`_DotWalks`). Each `node_modules`, or its scope
    directory, is listed once (`_listed`), so a name it does not list, which leads
    nowhere, is passed over unresolved, and each one read that is there, or cannot be
    listed, is kept (`modules`), as is each entry read, with its real path (`real`),
    by which a link a window changes on the way from one counts (`passed`), and a path
    it adds or deletes behind one that leads to no package of its name (`copied`)."""

    def __init__(
        self,
        root: Path,
        linking: Iterable[Path],
        packages: list[tuple[str, Path, dict[str, Any]]],
        dots: _DotWalks,
        directory_links: Iterable[Path],
    ) -> None:
        self.root = str(root)
        self.linking = sorted(map(str, linking))
        self.directory_links = sorted(map(str, directory_links))
        self.dots = dots
        # each name, with the package directory it names by the directory it resolves to,
        # and the targets of each package's manifest that climb out of it (`_climbing`)
        self.named: dict[str, dict[Path, Path]] = {}
        self.climbing: dict[str, tuple[str, list[str]]] = {}
        for name, pkg_dir, data in packages:
            if not _spells_a_path(name):  # no `node_modules` entry can spell it
                continue
            self.named.setdefault(name, {})[pkg_dir.resolve()] = pkg_dir
            if climbing := _climbing(data):
                self.climbing[str(pkg_dir.resolve())] = (name, climbing)
        # each name by the directory below a `node_modules` that lists it, `@x` for `@x/lib`,
        # with its last part there; and those no plain path spells, resolved as they stand
        self.groups: dict[str, dict[str, str]] = {}
        self.odd: list[str] = []
        for name in self.named:
            if all(part not in ("", ".", "..") for part in name.split("/")):
                group, _, leaf = name.rpartition("/")
                self.groups.setdefault(group, {})[leaf] = name
            else:
                self.odd.append(name)
        # each last part of those names by its directory, less its extension (`_stem`), `.`
        # where that leaves none, as every name the compiler tries for `@x/.hidden` begins
        # with one (`.d.hidden.ts`); and in `@types` each name as the types of a package
        # spell it, `x__lib` for `@x/lib`, as the compiler tries them before the package;
        # each with the last parts it is the stem of
        stemmed: dict[str, dict[str, set[str]]] = {}
        for group, leaves in self.groups.items():
            for leaf in leaves:
                stemmed.setdefault(group, {}).setdefault(_stem(leaf) or ".", set()).add(leaf)
                typed = f"{group[1:]}__{leaf}" if group else leaf
                stemmed.setdefault("@types", {}).setdefault(_stem(typed) or ".", set()).add(typed)
        self.stemmed = stemmed
        self.stems = {group: frozenset(by_stem) for group, by_stem in stemmed.items()}
        self.held: dict[str, frozenset[str] | None] = {}
        self.read: dict[str, frozenset[Path]] = {}
        self.above: dict[str, frozenset[Path]] = {}
        self.modules: list[str] = []
        # each `node_modules/<name>` read, with its real path, those that lead to the package
        # of their name, and each directory that holds one, with its real path (`straight`)
        self.real: dict[str, str] = {}
        self.led: set[str] = set()
        self.directories: dict[str, str] = {}
        # each directory a climbing target joins to, by its real path, None outside the
        # checkout, and those of them where nothing lies (`_real_dir`)
        self.reals: dict[str, str | None] = {self.root: self.root}
        self.absent: set[str] = set()
        # each climbing target's count of `..`, -1 for a rooted one, and the name it names
        # after them (`_landing`)
        self.climbs: dict[str, tuple[int, str]] = {}

    def at(self, directory: str) -> frozenset[Path]:
        """The packages the `node_modules` in `directory` leads to by their names."""
        if (found := self.read.get(directory)) is None:
            modules = os.path.join(directory, "node_modules")
            names = list(self.odd)
            if _listed(modules, self.held) != frozenset():  # one that is there, or unknown
                self.modules.append(modules)
                for group, leaves in self.groups.items():
                    listed = _listed(os.path.join(modules, group) if group else modules, self.held)
                    names += (
                        leaves.values()
                        if listed is None
                        else map(leaves.get, leaves.keys() & listed)
                    )
            out: set[Path] = set()
            for name in names:
                entry = os.path.join(modules, name)
                # realpath reads a link that loops as it stands, where resolve() raises
                # before Python 3.13
                real = self.real[entry] = os.path.realpath(entry)
                if (pkg_dir := self.named[name].get(Path(real))) is not None:
                    out.add(pkg_dir)
                    self.led.add(entry)
            found = self.read[directory] = frozenset(out)
        return found

    def up(self, directory: str) -> frozenset[Path]:
        """The packages the `node_modules` in `directory`, or in one above it up to the
        checkout's root, leads to by their names: those a file in `directory` can
        resolve through a link."""
        if (found := self.above.get(directory)) is None:
            parent = os.path.dirname(directory)
            further = parent != directory and directory != self.root
            found = self.at(directory) | (self.up(parent) if further else frozenset())
            self.above[directory] = found
        return found

    def within(self, directories: Iterable[Path]) -> frozenset[Path]:
        """The packages a `node_modules` in one of `directories`, or below one, leads to
        by their names: those a file below it can resolve through a link. The walk of the
        package scopes found those of the checkout (`linking`), and the walks of the
        dot-directories it passes over those below one (`_DotWalks`)."""
        out: set[Path] = set()
        for directory in directories:
            for linking in self._below(directory):
                out |= self.at(linking)
        return frozenset(out)

    def _below(self, directory: Path, seen: set[str] | None = None) -> list[str]:
        """The directories in or below `directory` that hold a `node_modules`, by its
        real path where it names a dot-directory, as `_DotWalks` reads it: a link on the
        way to it can lead elsewhere in the checkout, whose walk holds what lies there. So
        can a link to a directory below it, which that walk passes over, a dot-directory's
        among them (`directory_links`): the compiler reads a file below it by the link's
        path, so each `node_modules` below its target counts too, by that path,
        `packages/app/src/node_modules` where `packages/app/src` is a link to
        `shared/appsrc`, and below a link in that target in turn, each target once (`seen`),
        but where it lies in `directory` or holds the link, which leads back."""
        text = str(directory)
        if f"{os.sep}." in text:
            text = os.path.realpath(directory)
        trees = self.dots.trees(directory)
        dotted = sorted(str(d) for tree in trees for d in tree.linking)
        found = [*_in_or_below(self.linking, text), *_in_or_below(dotted, text)]
        links = self.directory_links
        if trees:
            links = sorted({*links, *(str(d) for tree in trees for d in tree.directory_links)})
        seen = set() if seen is None else seen
        for link in _in_or_below(links, text):
            real = self._directory(link)
            if real in seen or not _under(self.root, real) or _under(text, real):
                continue
            if _under(real, link):  # a link back up
                continue
            seen.add(real)
            found += [link + below[len(real) :] for below in self._below(Path(real), seen)]
        return found

    def reaching(self, config: Path, elsewhere: Iterable[Path]) -> frozenset[Path]:
        """The packages a file of the config in `config`, whose files can also lie in
        `elsewhere` (`_included_elsewhere`), can resolve through a link: from a
        `node_modules` in or above one of those directories, or below one."""
        tops = [config, *elsewhere]
        parts = {self.within(tops), *(self.up(str(top)) for top in tops)} - {frozenset()}
        # one set as it is, with no copy: most configs reach through one directory's chain
        return parts.pop() if len(parts) == 1 else frozenset().union(*parts)

    def passed(self, relinked: frozenset[str]) -> bool:
        """Whether one of the links a window changes (`relinked`) lies on the way from a
        `node_modules/<name>` read here (`at`) to what it leads to at the head, a package
        of the checkout or none, or at the path of one, which the head can then list no
        more: where `node_modules/@x` is a link to `packages`, retargeting `packages/lib`
        from `versions/v1` to `versions/v2`, or deleting it, moves the import of `@x/lib`
        though neither version changes (tsc 5.9.3).

        - A link in or named `node_modules` counts wherever it lies: a file below the
          directory that holds that `node_modules` resolves a name through it first, and
          one the window deletes below a config's directory is read nowhere here, as the
          head can then hold no `node_modules` there: git takes away the directories a
          deletion empties.
        - Each directory of entries counts by its own names (`_FilesAtBase._names`): a link
          on the way to it, or at the last part of a package's name in it.
        - The compiler reads a package's `package.json` through the entry, so a link on the
          walk to it counts (`_reads_through`); what else it reads there it reads by the
          package's entries (`_resolution_moved`). An entry that leads to no package of
          its name counts as a directory, by any link below it, as the files the compiler
          takes there are not computed here.
        - An entry of such a directory that is no link, or a link straight to its real
          path (`straight`), passes no link past the directory, so its walk is read from
          its real path.

        Each directory is read once and each entry by at most one read of its link, so a
        `node_modules/@x` pnpm writes, whose links lead straight to the packages, or one a
        link to a scope directory reaches, costs little more than its listing."""
        if any("node_modules" in path.split("/") for path in relinked):
            return True
        names_of = _FilesAtBase(Path(self.root), frozenset(), frozenset())._names
        relinks = _relinks(relinked)
        scopes: set[str] = set()
        for directory in self.read:
            modules = os.path.join(directory, "node_modules")
            for group, leaves in self.groups.items():
                scopes.add(scope := os.path.join(modules, group) if group else modules)
                for name in names_of(Path(scope)):
                    if relinks.reached(name) or not leaves.keys().isdisjoint(
                        relinks.leaves.get(name, ())
                    ):
                        return True
        # each path once: the entries of many `node_modules` lead to one package
        walked: set[tuple[str, bool]] = set()
        for at, real in self.real.items():
            scope, _, leaf = at.rpartition(os.sep)
            # past a directory named above: an entry that is no link, whose real path is
            # that of its directory with its last part, or a link straight to its real path
            past = scope in scopes and (
                real == os.path.join(self._directory(scope), leaf) or self.straight(at, real)
            )
            walked.add((real if past else at, at in self.led))
        asked = [Path(path, "package.json") if led else Path(path) for path, led in walked]
        return _reads_through(Path(self.root), relinked, asked)

    def copied(self, touched: frozenset[str]) -> bool:
        """Whether a path the window adds or deletes, or a `package.json` it changes in a
        `node_modules` or a dot-directory (`touched`), moves an import of a package's name
        through a copy of it nearer than the package, which the compiler takes first (tsc
        5.9.3): one in a `node_modules` by its path (`_in_modules`), one behind a link on
        the way to a `node_modules/<name>` the check reads (`_behind_a_link`), or a file a
        link in a copy, or a field of its manifest, leads to (`_led_on`). Each reads more
        than the compiler takes, never less."""
        if not touched:
            return False
        if any(self._in_modules(path) for path in touched):
            return True
        behind = self._behind()
        return any(self._behind_a_link(path, behind) for path in touched) or self._led_on(
            touched, behind.copies
        )

    def leads_into(self, paths: Iterable[str]) -> bool:
        """Whether one of `paths`, the `package.json` files a window changes in a
        `node_modules` or a dot-directory, or in a plain directory where it moves a field
        a link's reader takes (`_SCOPE_FIELDS`, `_IDENTITY_FIELDS`), lies at or below what
        an entry the check reads leads to (`real`), the package of its name or not: the
        compiler reads the package, or the copy, there by that manifest, as by a plain
        directory's (`exports_moved`), which reads none in a dot-directory, as
        `.github/actions/x/package.json`, which no entry leads to, moves no import."""
        ends = set(self.real.values()) if paths else set()
        for path in paths:
            at = os.path.join(self.root, path)
            while at != self.root and at not in ends:
                at = os.path.dirname(at)
            if at != self.root:
                return True
        return False

    def _in_modules(self, path: str) -> bool:
        """Whether `path` lies in a `node_modules`, any of those on its way, at a name that
        begins with that of a package of the checkout less its extension (`_stem`):
        `<nm>/@x/lib/index.ts`, or `<nm>/@x/lib.ts`, `<nm>/@x/chart.ts` for `@x/chart.js`
        and `<nm>/@x/lib-native.ts` under `-native`, as the compiler tries the package's
        own path as a file, a suffix and an extension joined to it as text, or in
        `@types`, `@types/x__lib/index.d.ts`. Such a copy of the package, which git tracks
        where `.gitignore` names the root's `/node_modules/` alone, takes the import of
        its name from a file below that directory before one further up, as a link there
        does (`passed`), and its `package.json` names the file it takes, so a change of
        that alone, by any field, moves the import too: `types` switched from `a.d.ts` to
        `b.d.ts`, or the `version` or `peerDependencies` the compiler merges two copies
        of one name by. A name that begins so counts too, which rebuilds more than the copy
        needs: `lib-extra` for `lib`, and a dependency the checkout commits, `webpack/` for
        a package `web`, `typescript/` for `types`, or `@x/chart/` for `@x/chart.js`. A
        path in a `node_modules` by any other name counts for nothing here."""
        parts = path.split("/")
        for at in (at for at, part in enumerate(parts[:-1]) if part == "node_modules"):
            group, rest = parts[at + 1], parts[at + 2 :]
            if not group.startswith("@"):
                group, rest = "", parts[at + 1 :]
            stems = self.stems.get(group, frozenset())
            first = rest[0] if rest else ""
            if any(first[:end] in stems for end in range(1, len(first) + 1)):
                return True
        return False

    def _behind_a_link(self, path: str, behind: _Behind) -> bool:
        """Whether `path` lies where a link on the way to a name in a `node_modules` leads
        it (`_behind`): where a nearer `node_modules/@x` is a link to `vendor/`, `@x/lib`
        takes `vendor/lib/index.ts`, or `vendor/lib.ts`, before the package, and so it does
        through a nearer `node_modules` linked to `vendor/nm`
        (`vendor/nm/@x/lib/index.ts`), a `node_modules/@x/lib` linked to `vendor/lib`, or a
        `node_modules/@types` linked to `vendor/types` (`vendor/types/x__lib.d.ts`),
        whether a link reaches the package or not. So `path` counts at or below one of the
        `ends`, and below one of the `places` at a name that begins with a package's stem,
        but where the entry there leads to the package of that name, whose own path
        `_OwnAt` reads and whose files `_resolution_moved` does (`_unread`): any path
        there, `vendor/lib/notes.txt` among them, which rebuilds more than the compiler
        needs. A scope directory below a `node_modules`' real path counts by its own
        scope."""
        at, below = os.path.join(self.root, path), ""
        while at != self.root and (parent := os.path.dirname(at)) != at:
            if at in behind.ends:
                return True
            name = at[len(parent) + 1 :]
            for group, read_at in behind.places.get(parent, {}).items():
                scope, leaf = read_at, name
                if not group and name.startswith("@"):
                    group, scope, leaf = name, os.path.join(read_at, name), below
                if self._unread(scope, group, leaf):
                    return True
            at, below = parent, name
        return False

    def _led_on(self, touched: frozenset[str], copies: dict[str, str]) -> bool:
        """Whether a path of `touched` lies where the compiler reaches past a copy at a
        package's name, or its types' (`_behind`), as the other checks do not read:

        - at or below a name a link below the copy leads through (`_linked_below`), as a
          copy's `index.ts` linked to `shared/x.ts` leads `@x/lib` on;
        - at a name that begins as every one the compiler tries for a target of the
          copy's `package.json` that climbs out of it does (`_climbing`, `_start`): the
          target joined to the path the entry is read at, as the compiler joins it, not
          to its real path, `packages/shared/lib` for `types` `../../../../shared/lib.d.ts`
          of `vendor/lib` read at `packages/app/node_modules/@x/lib`, `lib` for one at the
          checkout's root; and so for a package an entry leads to, where that join begins
          otherwise than its join to the package's own path, which `_resolution_moved`
          reads.

        A name that begins so counts too, `packages/shared/lib-old.d.ts` among them, which
        rebuilds more than the compiler needs. Each copy is read once, by its real path,
        each package's own join once, and an entry's join not where it lands in the
        entry's own `node_modules` where nothing lies (`_landing`), as most do."""
        reals = set(copies.values())
        names = _linked_below(Path(self.root), map(Path, reals)) if reals else set()
        climbing = {real: found for real in reals if (found := _climbing(_manifest(Path(real))))}
        empty = _EmptyAt(self, touched)
        starts: set[str] = set()
        for at, real in copies.items():
            name = at.rpartition(f"{os.sep}node_modules{os.sep}")[2]
            for target in climbing.get(real, ()):
                landing = self._landing(name, target)
                if landing and empty[at[: -len(landing[0])], landing[1]]:
                    continue
                if (start := self._start(at, target)) is not None:
                    starts.add(start)
        # each package's entries, all at its own name, so each target is read once for all
        led: dict[str, list[str]] = {}
        for at, real in self.real.items() if self.climbing else ():
            if real in self.climbing and at in self.led:
                led.setdefault(real, []).append(at)
        for real, ats in led.items():
            name, targets = self.climbing[real]
            for target in targets:
                own, landing = self._start(real, target), self._landing(name, target)
                for at in ats:
                    if landing and empty[at[: -len(landing[0])], landing[1]]:
                        continue
                    # the package's own join `_resolution_moved` reads, but where Node
                    # writes a lone surrogate of the target as U+FFFD, which it does not
                    if (start := self._start(at, target)) is None:
                        continue
                    if start != own or "\ufffd" in target:
                        starts.add(start)
        return any(
            (names and any(name in names for name in (path, *_directories([path]))))
            or (starts and any(path[:end] in starts for end in range(len(path) + 1)))
            for path in touched
        )

    def _landing(self, name: str, target: str) -> tuple[str, str] | None:
        """Where `target` of the package or copy at `name` in a `node_modules` lands where
        it stays in that `node_modules`: the end `/node_modules/<name>` of the entry's path,
        and the name in that `node_modules` the join passes, `dist` for
        `../../dist/<p>/index.d.ts` at `@x/<p>`; None for one that climbs out of it or is
        rooted. Where the listing lacks that name, and no path of the window lies below the
        `node_modules`' real path (`_EmptyAt`), nothing the compiler can take there moves,
        so the join is not read, as each member's `node_modules/@x` linked to `packages`
        joins each package's target. Each target is parsed once (`climbs`)."""
        if (parsed := self.climbs.get(target)) is None:
            parts = os.path.normpath(target).split("/")
            up = next((n for n, part in enumerate(parts) if part != ".."), len(parts))
            first = parts[up] if up < len(parts) else ""
            parsed = self.climbs[target] = (-1 if os.path.isabs(target) else up, first)
        up, first = parsed
        if up < 0 or up > (depth := name.count(os.sep) + 1):
            return None
        passed = name.split(os.sep, 1)[0] if up < depth else first
        return f"{os.sep}node_modules{os.sep}{name}", passed

    def _start(self, directory: str, target: str) -> str | None:
        """The root-relative text each name the compiler tries for `target` joined to
        `directory` begins with: its part before any `*`, less a known extension
        (`_SUFFIXED_EXT`), joined to `directory` as text, as the compiler joins it, then
        read through the links on the way to its directory (`_real_dir`): `lib` for
        `lib.d.ts` at the root, `types/` for `types/*`. None outside the checkout."""
        head = target.split("*", 1)[0]
        joined = os.path.normpath(os.path.join(directory, head))
        parent, leaf = (joined, "") if head.endswith("/") else os.path.split(joined)
        if (real := self._real_dir(parent)) is None:
            return None
        rel, leaf = real[len(self.root) + 1 :], _SUFFIXED_EXT.sub("", leaf)
        return f"{rel}/{leaf}" if rel else leaf

    def _real_dir(self, path: str) -> str | None:
        """The real path of the directory `path`, None outside the checkout, read once for
        each directory on the way: one its directory's listing (`_listed`) lacks, or that is
        no link, lies at its name below that directory's real path, so a path where nothing
        lies costs no system call past the listings, and nothing lies below it."""
        chain, at = [], path
        while at not in self.reals:
            if not _under(self.root, at):
                real = os.path.realpath(at) if _spells_a_path(at) else None
                self.reals[at] = real if real is not None and _under(self.root, real) else None
                break
            chain.append(at)
            at = os.path.dirname(at)
        for at in reversed(chain):
            if (up := self.reals[os.path.dirname(at)]) is None:
                self.reals[at] = None
                continue
            name, real = os.path.basename(at), os.path.join(up, os.path.basename(at))
            listed = None if up in self.absent else _listed(up, self.held)
            if up in self.absent or (listed is not None and name not in listed):
                self.absent.add(real)
            elif os.path.islink(real):
                real = os.path.realpath(real)
            self.reals[at] = real if _under(self.root, real) else None
        return self.reals[path]

    def _unread(self, scope: str, group: str, name: str) -> bool:
        """Whether the compiler can take a file at `name` in the directory `scope`, where the
        names of `group` lie, for a package's own path, or its types', that the check reads
        nowhere else: `name` begins with the stem of such a name whose entry in `scope`
        leads to no package of that name (`led`), and its own entry there leads to none
        either. Where one leads to the package, `_OwnAt` reads the files the compiler
        tries beside it, `packages/lib.ts` beside `packages/lib/` that `node_modules/@x`
        linked to `packages` leads `@x/lib` to, and `_resolution_moved` those it takes in
        it: so for `packages/p101`, which `node_modules/@x/p101` leads to beside no entry
        of `p1`."""
        stemmed = self.stemmed.get(group, {})
        return os.path.join(scope, name) not in self.led and any(
            os.path.join(scope, leaf) not in self.led
            for end in range(1, len(name) + 1)
            for leaf in stemmed.get(name[:end], ())
        )

    def _behind(self) -> _Behind:
        """Where the names `copied` reads lead in each `node_modules` read here (`at`),
        there or a link that leads nowhere at the head (`_Behind`). A scope directory that
        is no link, or that the head lacks, as where the window deletes all it held, lies
        at its name below the `node_modules`' real path, and so does an entry that is no
        link below its directory's; a link the window changes on the way counts by
        `passed`. Each `node_modules` costs one real path, one link test for each scope its
        listing holds and the listing of each (`_listed`), most of which `at` has read, so
        a layout of many scopes, most of them in no `node_modules`, costs no more than its
        listings."""
        ends = {real for entry, real in self.real.items() if entry not in self.led}
        found = _Behind(ends, {}, {})
        # each scope directory's entries by its real path, as every one of that real path
        # lists the same entries, which lead to the same places
        read: dict[tuple[str, str], list[tuple[str, str, bool]]] = {}
        for directory in self.read:
            modules = os.path.join(directory, "node_modules")
            if not os.path.lexists(modules):
                continue
            real, listed = self._directory(modules), _listed(modules, self.held)
            found.places.setdefault(real, {}).setdefault("", modules)
            groups = self.stems.keys() if listed is None else self.stems.keys() & {"", *listed}
            for group in groups:
                scope, behind = modules, real
                if group:
                    scope, behind = os.path.join(modules, group), os.path.join(real, group)
                    if os.path.islink(scope):
                        behind = os.path.realpath(scope)
                        found.places.setdefault(behind, {}).setdefault(group, scope)
                if (entries := read.get((behind, group))) is None:
                    entries = read[behind, group] = self._entries(scope, group, behind)
                for name, end, copy in entries:
                    found.ends.add(end)
                    if copy:
                        found.copies[os.path.join(scope, name)] = end
        return found

    def _entries(self, scope: str, group: str, behind: str) -> list[tuple[str, str, bool]]:
        """The entries of the scope directory `scope` of `group`, whose real path is
        `behind`, at a name the compiler can take for a package's own path, or its types',
        that no entry of the package's there reads (`_unread`), each with its real path and
        whether it lies at a package's whole name, or its types', a copy (`_Behind`)."""
        exact = set().union(*self.stemmed.get(group, {}).values())
        found = []
        for name in _listed(scope, self.held) or ():
            if not self._unread(scope, group, name):
                continue
            entry = os.path.join(scope, name)
            if (end := self.real.get(entry)) is None:
                linked = os.path.islink(entry)
                end = os.path.realpath(entry) if linked else os.path.join(behind, name)
            found.append((name, end, name in exact))
        return found

    def straight(self, path: str, real: str) -> bool:
        """Whether `path` is a link straight to its real path `real`, so the walk past it
        reads `real` alone, as pnpm's `packages/<p>/node_modules/@x/lib` lead to
        `packages/lib`.

        - Its target, joined to the real path of its directory, is `real`.
        - Its target climbs (`..`) only at its start: after a name, the walk climbs from
          where a link at that name leads."""
        try:
            target = os.readlink(path)
        except OSError:
            return False
        # the target's parts as text, not one `PurePosixPath` for each entry `passed`
        # reads; an empty part and `.` name nothing, as in `PurePosixPath.parts`
        skipped = ("", ".", "..")
        named = itertools.dropwhile(lambda part: part in skipped, target.split("/"))
        directory = self._directory(os.path.dirname(path))
        return ".." not in named and os.path.normpath(os.path.join(directory, target)) == real

    def _directory(self, path: str) -> str:
        """The real path of the directory `path`, read once."""
        if (real := self.directories.get(path)) is None:
            real = self.directories[path] = os.path.realpath(path)
        return real


class _OwnAt:
    """Where a window can move a file the compiler tries for a package's own path
    (`scip_ts_paths._own_paths`, of the module `rewrite`).

    The compiler tries `<nm>/<name>` as a file, a module suffix and an extension joined to
    it as text, in each `node_modules` on its way up from the importing file, whether that
    one lists the name, or leads it to the package, or not, and follows the links on the
    way: through a nearer `node_modules/@x` linked to `vendor/`, `@x/lib` takes
    `vendor/lib.ts` before the package (tsc 5.9.3). So the check reads it in each
    `node_modules` the `links` read (`_Links.modules`), or beside the package's directory
    where they read none. Such a file lies in the directory of `<nm>/<name>`, `<nm>/@x`
    for `@x/lib`, and the window moves it only where (`_near`):

    - that directory lists a name it takes;
    - the window adds or deletes one below the directory;
    - the window changes a link on the way to the directory or in it;
    - the directory cannot be listed.

    Under a suffix that holds a `/` such a file lies below `<nm>/<name>`, and so below its
    real path, where the window moves it by its name (`_inside`). Each directory is read
    once a window, so a real `node_modules/@x`, which holds the links pnpm writes and no
    module, costs one read, not one for each package and form; where the window changes a
    link, each link in it is read once more for each package and suffix set, for where it
    leads (`_Links.straight`)."""

    def __init__(
        self,
        root: Path,
        rewrite: Any,
        links: _Links,
        window: tuple[_FilesAtBase, frozenset[str], frozenset[str]],
    ) -> None:
        self.root, self.rewrite, self.links = root, rewrite, links
        self.exts = rewrite.RESOLVED_EXTS
        self.at_base, self.touched, self.relinked = window
        self.below = _directories(self.touched)
        # each directory with the names a file there can move by, None for any, and those
        # the window adds or deletes below
        self.near: dict[str, frozenset[str] | None] = {}
        self.entered: set[str] = set()
        # each scope's directory in each `node_modules` read, and those a file can move in
        self.scopes: dict[str, tuple[list[str], list[str]]] = {}
        # each last part of a name, under some suffixes, with the names its files take
        self.tried: dict[tuple[str, frozenset[str]], dict[str, frozenset[str] | None]] = {}
        # each package, under some suffixes, with the paths `moving` gives for it
        self.entries: dict[tuple[str, Path, frozenset[str]], tuple[Path, ...]] = {}
        # each scope entry's real path with the names a file there can move by, None for
        # any (`_moved_in`)
        self.moved: dict[str, frozenset[str] | None] = {}

    def moving(self, name: str, pkg_dir: Path, suffixes: Collection[str]) -> tuple[Path, ...]:
        """The paths `<nm>/<name>` of the package named `name` in `pkg_dir` where the
        window can move a file the compiler tries for its own path under the module
        suffixes `suffixes` (`_moves`), read once. A suffix that holds a `/` puts such a
        file below a name with no extension, so each directory is read for it, not only
        those `_open` keeps."""
        key = (name, pkg_dir, frozenset(suffixes))
        if (found := self.entries.get(key)) is None:
            leaf, every, opened = self._scopes(name, pkg_dir)
            tried = self._tried(leaf, suffixes)
            scopes = every if any(below is not None for below in tried.values()) else opened
            found = tuple(Path(scope, leaf) for scope in scopes if self._moves(scope, tried))
            self.entries[key] = found
        return found

    def opened(self, name: str, pkg_dir: Path) -> list[Path]:
        """The paths `<nm>/<name>` of the package named `name` in `pkg_dir` whose directory
        the window can move a file in (`_open`), as for any suffix joined to them as text
        (`_extensionless`)."""
        leaf, _every, opened = self._scopes(name, pkg_dir)
        return [Path(scope, leaf) for scope in opened]

    def _scopes(self, name: str, pkg_dir: Path) -> tuple[str, list[str], list[str]]:
        """The last part of `name` and the directories of `<nm>/<name>` in the
        `node_modules` read, each and those the window can move a file in (`_open`); the
        package's directory, by its own last part, where none is read or no path spells
        that part."""
        group, _, leaf = name.rpartition("/")
        if not self.links.modules or leaf in ("", ".", ".."):
            parent = str(pkg_dir.parent)
            return pkg_dir.name, [parent], [parent] if self._open(parent) else []
        if (found := self.scopes.get(group)) is None:
            every = [os.path.join(m, group) if group else m for m in self.links.modules]
            found = self.scopes[group] = (every, [d for d in every if self._open(d)])
        return leaf, *found

    def _tried(self, leaf: str, suffixes: Collection[str]) -> dict[str, frozenset[str] | None]:
        """The names the files the compiler tries for a package's own path at
        `<nm>/<leaf>` under the module suffixes `suffixes` take in its directory, each
        with the names below it a suffix that holds a `/` puts such a file at, or None
        where the file is the name itself (`scip_ts_paths.as_file`, `_suffixed`): `lib.ts`
        and `lib.native.ts` among them for `lib` under `.native`, and `lib` with
        `native.ts` below it under `/native`."""
        key = (leaf, frozenset(suffixes))
        if (found := self.tried.get(key)) is None:
            found = self.tried[key] = {}
            for path in _suffixed(self.rewrite.as_file(Path(), leaf), suffixes):
                first, *rest = path.parts
                below = found.get(first, frozenset())
                found[first] = None if not rest or below is None else below | {rest[0]}
        return found

    def _moves(self, scope: str, tried: dict[str, frozenset[str] | None]) -> bool:
        """Whether the window can move one of the files `tried` names (`_tried`) in the
        directory `scope`: one whose name `scope` lists, or the window adds or deletes
        below it (`_near`), or one below such a name (`_inside`); any, where any name can
        move there."""
        if (near := self._near(scope)) is None:
            return True
        return any(
            (below := tried[first]) is None or self._inside(os.path.join(scope, first), below)
            for first in tried.keys() & near
        )

    def _inside(self, path: str, names: frozenset[str]) -> bool:
        """Whether the window can move a file at one of `names` in the directory `path` a
        scope lists, `<nm>/@x/lib` under `/native`, or below one.

        Such a file lies below the real path of `path` at both ends but where a link the
        window changes lies on the way to it, so it can move only where:

        - such a link lies on the way to the scope or in it (`_near`, read before);
        - `path` is no link straight to that real path (`_Links.straight`), and such a
          link lies past it or below it (`_reads_through`);
        - such a link lies on the way to that real path (`_moved_in`);
        - that real path cannot be listed;
        - that real path lists one of `names`;
        - the window adds, deletes or relinks a path at one of `names` in that real path,
          or below one (`_moved_in`)."""
        real = self.links.real.get(path) or os.path.realpath(path)
        if (
            self.relinked
            and not self.links.straight(path, real)
            and _reads_through(self.root, self.relinked, [Path(path)])
        ):
            return True
        listed = _listed(real, self.links.held)
        moved = self._moved_in(real)
        return listed is None or moved is None or not names.isdisjoint(listed | moved)

    def _moved_in(self, real: str) -> frozenset[str] | None:
        """The names a file in the directory `real` can move by, read once.

        - The first name below `real` of each path the window adds, deletes or relinks
          there.
        - None, for any name, where a link the window changes lies on the way to `real`."""
        if real in self.moved:
            return self.moved[real]
        at = os.path.relpath(real, self.root)
        start = _prefix(at)
        found: frozenset[str] | None = None
        if not _relinks(self.relinked).reached(at):
            window = [*self.relinked, *(self.touched if at in self.below else ())]
            found = frozenset(
                p[len(start) :].partition("/")[0] for p in window if p.startswith(start)
            )
        self.moved[real] = found
        return found

    def _open(self, scope: str) -> bool:
        """Whether the window can move a file in the directory `scope` under a suffix that
        holds no `/`, or any suffix unknown here (`_near`): where `scope` lists a name
        with an extension the compiler adds (`scip_ts_paths.RESOLVED_EXTS`), as such a
        file's name ends with one, or the window adds or deletes a path below it, or any
        name can move there."""
        near = self._near(scope)
        return near is None or scope in self.entered or any(n.endswith(self.exts) for n in near)

    def _near(self, scope: str) -> frozenset[str] | None:
        """The names a file the compiler tries in the directory `scope` can move by, read
        once.

        - The names `scope` lists.
        - The first name below `scope` of each path the window adds or deletes below it,
          by any name `scope` has (`_FilesAtBase._names`), its real path among them: the
          base holds a file the head does not list only where the window deletes it.
        - None, for any name, where `scope` cannot be listed, or a link the window changes
          lies on the way to it or in it (`_reads_through`)."""
        if scope in self.near:
            return self.near[scope]
        listed = _listed(scope, self.links.held)
        if listed is None or (
            self.relinked and _reads_through(self.root, self.relinked, [Path(scope)])
        ):
            self.near[scope] = None
            return None
        starts = [_prefix(n) for n in self.at_base._names(Path(scope)) & self.below]
        window = {
            path[len(start) :].partition("/")[0]
            for start in starts
            for path in self.touched
            if path.startswith(start)
        }
        if window:
            self.entered.add(scope)
        found = self.near[scope] = listed | window
        return found


class _DotWalks:
    """The walks of the dot-directories of the checkout `root`. The walk of its package
    scopes (`scip_ts_paths.package_tree`, of the module `rewrite`) goes into none of them
    and lists each it passes (`hidden`); each is walked here once, the same way, and that
    walk lists those below it in turn. `.git`, which holds no file of the checkout, is
    not walked, nor is a link, which the walk of the checkout does not follow into a
    plain directory either, nor anything whose real path lies outside the checkout. A file
    in a dot-directory joins a project as one in a plain directory does, has its nearest
    `package.json` there (`_self_named`) and resolves a package's name through a
    `node_modules` there (`_Links`)."""

    def __init__(self, root: Path, rewrite: Any, hidden: Iterable[Path]) -> None:
        self.root, self.rewrite = root, rewrite
        self.hidden = sorted(map(str, hidden))
        self.walked: dict[Path, Any] = {}
        self.found: dict[Path, list[Any]] = {}

    def trees(self, directory: Path) -> list[Any]:
        """The walks of each dot-directory in or below `directory`, and of each on the way
        to it from the root, which find the package scopes and the `node_modules` there:
        each of the checkout's for a directory that holds the root, and none for one
        beside it. A directory whose path names a dot-directory is read by its real path,
        as the walks go into that path. Each directory's are read once."""
        if (found := self.found.get(directory)) is None:
            named = f"{os.sep}." in str(directory)
            real = Path(os.path.realpath(directory)) if named else directory
            text, inside = str(real), real.is_relative_to(self.root)
            parts = real.relative_to(self.root).parts if inside else ()
            found = [
                self._walk(self.root.joinpath(*parts[: at + 1]))
                for at, part in enumerate(parts)
                if part.startswith(".")
            ]
            # those below it, from the innermost walk it lies in, else from the checkout's
            listing = sorted(map(str, found[-1].hidden)) if found else self.hidden
            todo = [Path(d) for d in _in_or_below(listing, text) if d != text]
            while todo:
                if (dot := todo.pop()).name != ".git" and not dot.is_symlink():
                    found.append(self._walk(dot))
                    todo += found[-1].hidden
            self.found[directory] = found
        return found

    def _walk(self, dot: Path) -> Any:
        """The walk of the dot-directory `dot` (`scip_ts_paths.package_tree`), once."""
        if dot not in self.walked:
            self.walked[dot] = self.rewrite.package_tree(dot)
        return self.walked[dot]

    def scopes(self, directory: Path) -> list[tuple[str, Path, dict[str, Any]]]:
        """The package scopes the walks of `directory` find (`trees`)."""
        return [scope for tree in self.trees(directory) for scope in tree.scopes]

    def walked_scopes(self) -> list[tuple[str, Path, dict[str, Any]]]:
        """The package scopes each walk so far found, each once: no walk goes into a
        dot-directory below its own."""
        return [scope for tree in self.walked.values() for scope in tree.scopes]


def _in_or_below(listing: list[str], directory: str) -> list[str]:
    """The paths of the sorted `listing` that are `directory` or lie below it, `/` among
    the directories."""
    head = directory.rstrip(os.sep)
    low = bisect.bisect_left(listing, head)
    high = bisect.bisect_left(listing, head + chr(ord(os.sep) + 1))
    return [d for d in listing[low:high] if d == directory or d.startswith(head + os.sep)]


def _listed(directory: str, held: dict[str, frozenset[str] | None]) -> frozenset[str] | None:
    """The names `directory` lists, read once into `held`: none where it does not exist,
    None where it cannot be listed otherwise, so each name in it is resolved."""
    if directory not in held:
        try:
            held[directory] = frozenset(os.listdir(directory))
        except (FileNotFoundError, NotADirectoryError):
            held[directory] = frozenset()
        except ValueError:  # a NUL, or a name the file system's encoding cannot spell
            held[directory] = frozenset()
        except OSError:
            held[directory] = None
    return held[directory]


def _stubbed(member: Path) -> bool:
    """Whether the harness indexes the member directory `member` through a generated config
    beside a stub `package.json` it writes there (`index_workspace`): one that holds
    neither a `tsconfig.json` nor a `package.json`. The stub makes the member the innermost
    package holding that config, as the rewrite reads it."""
    return member.is_dir() and not any(
        (member / name).is_file() for name in ("tsconfig.json", "package.json")
    )


class _ReadPaths:
    """The checkout as it is, as `scip_ts_paths` reads it on disk, each path a read of a
    package's sources asks about kept (`asked`)."""

    def __init__(self) -> None:
        self.asked: set[Path] = set()

    def is_file(self, path: Path) -> bool:
        self.asked.add(path)
        return path.is_file()

    def is_dir(self, path: Path) -> bool:
        self.asked.add(path)
        return path.is_dir()

    def entries(self, directory: Path, keep: Callable[[str], bool]) -> Iterator[tuple[str, bool]]:
        self.asked.add(directory)
        names = sorted(filter(keep, os.listdir(directory)))
        return ((name, os.path.isfile(directory / name)) for name in names)


def _reads_through(root: Path, relinked: frozenset[str], asked: Iterable[Path]) -> bool:
    """Whether a read of the paths `asked` passes one of `relinked`: a path it asks about,
    or a name its resolution passes (`_reported_names`), is one of them, lies below one,
    or holds one, as a directory whose entries it lists (`_Relinks.met`). `_FilesAtBase`
    gives each path those names without the walk where it can."""
    names_of = _FilesAtBase(root, frozenset(), frozenset())._names
    relinks = _relinks(relinked)
    return any(relinks.met(name) for path in asked for name in names_of(path))


class _Relinks:
    """The root-relative paths of the links a window changes, read once for the questions
    the link checks ask of each name a read passes (`_relinks`): whether one of them lies
    at the name or on the way to it (`reached`), below it (`held`, `met`), or in it, by
    its last part (`leaves`). Each answer costs a few set lookups for each part of the
    name, not a comparison with each link, which a window that adds thousands of links
    would pay for each name read."""

    def __init__(self, relinked: frozenset[str]) -> None:
        self.paths = relinked
        self.held = _directories(relinked)
        self.leaves: dict[str, set[str]] = {}
        for path in relinked:
            parent, _, leaf = path.rpartition("/")
            self.leaves.setdefault(parent or ".", set()).add(leaf)

    def reached(self, name: str) -> bool:
        """Whether one of the links is `name` or lies on the way to it."""
        while name:
            if name in self.paths:
                return True
            name = name.rpartition("/")[0]
        return False

    def met(self, name: str) -> bool:
        """Whether one of the links is `name`, lies on the way to it or below it."""
        return name in self.held or self.reached(name)


@functools.lru_cache(maxsize=8)
def _relinks(relinked: frozenset[str]) -> _Relinks:
    """The links a window changes (`relinked`), indexed once (`_Relinks`)."""
    return _Relinks(relinked)


def _relinked_at(checkout: Path, base: str | None, changed: frozenset[str]) -> frozenset[str]:
    """The paths of `changed` that `git diff --raw` from `base` to the checkout's commit, the
    window's head, reports with a link at either end, by the modes of its records: a link
    retargeted in place, added or deleted, or a file turned into a link or a link into a
    file, as when a directory link gives way to a directory of that name. None without a
    base, where each changed path is an added one (`_added_at`)."""
    if not base or not changed:
        return frozenset()
    listed = _git_out(
        checkout,
        *("diff", "--no-ext-diff", "--no-textconv"),
        *("--raw", "-z", "--no-renames", "--diff-filter=ADMT"),
        *("--end-of-options", base, "HEAD"),
    )
    fields = listed.split(b"\0")
    # `:<old mode> <new mode> <old id> <new id> <status>`, then the path
    linked = {
        posix_path(os.fsdecode(name))
        for meta, name in zip(fields[0:-1:2], fields[1::2], strict=True)
        if b"120000" in meta.removeprefix(b":").split(b" ")[:2]
    }
    return changed & linked


def _added_at(checkout: Path, base: str | None, changed: frozenset[str]) -> frozenset[str]:
    """The paths of `changed` the window added: those `git diff` from `base` to the
    checkout's commit, the window's head, lists as added, each of them without a base."""
    if not base or not changed:
        return changed
    listed = _git_out(
        checkout,
        *("diff", "--no-ext-diff", "--no-textconv"),
        *("--name-only", "-z", "--no-renames", "--diff-filter=A"),
        *("--end-of-options", base, "HEAD"),
    )
    return changed & {posix_path(os.fsdecode(name)) for name in listed.split(b"\0") if name}


def _directories(paths: Iterable[str]) -> frozenset[str]:
    """Each directory one of `paths` lies below, the checkout root's `.` among them."""
    return frozenset(d.as_posix() for path in paths for d in PurePosixPath(path).parents)


class _FilesAtBase:
    """The files the workspace rewrite reads a package's sources from
    (`scip_ts_paths.Files`) as a window's base held them: the checkout's files but those
    the window added, and the directories every file below which it added, with each file
    it deleted and each directory that one lay in. A path reads by each name git can
    report a change of it under (`_reported_names`): it reads as added or deleted where
    the window added or deleted it, a link on the way to it or the file it leads to, and a
    directory reached through a link lists what the window added or deleted below the
    link's target. A link the window retargets reads as its target at the head."""

    def __init__(self, root: Path, added: frozenset[str], deleted: frozenset[str]) -> None:
        self._root = root
        self._added = added
        self._deleted = deleted
        self._adding = _directories(added)
        self._held = _directories(deleted)
        self._top = str(root)
        self._walked: dict[str, tuple[bool, str | None]] = {self._top: (True, None)}

    def _names(self, path: Path) -> set[str]:
        # a path below a directory the walk from the root reaches through no link, itself
        # none, has its own name, and the first directory on the way the tree lacks, alone:
        # the walk (`_reported_names`) passes no link to it, and it resolves there
        text = str(path)
        if text.startswith(self._top + "/") and "/../" not in text and not text.endswith("/.."):
            plain, missing = self._walk(os.path.dirname(text))
            if plain and missing is not None:
                return {text[len(self._top) + 1 :], missing}
            if plain and not os.path.islink(text):
                return {text[len(self._top) + 1 :]}
        return _reported_names(path, self._root, self._root)

    def _walk(self, directory: str) -> tuple[bool, str | None]:
        """Whether the walk from the tree's root to `directory` passes no link and no file,
        and the root-relative name of the first directory on the way the tree lacks."""
        chain: list[str] = []
        at = directory
        while at not in self._walked:
            # `_names` asks only below the root, which `_walked` holds; a path outside it
            # would otherwise climb to `/` and loop there
            if not at.startswith(self._top + "/"):
                self._walked[at] = (False, None)
                break
            chain.append(at)
            at = os.path.dirname(at)
        for at in reversed(chain):
            plain, missing = self._walked[os.path.dirname(at)]
            if plain and missing is None:
                if os.path.islink(at):
                    plain = False
                elif not os.path.isdir(at):  # a file on the way, or the first missing name
                    plain = not os.path.lexists(at)
                    missing = at[len(self._top) + 1 :]
            self._walked[at] = (plain, missing if plain else None)
        return self._walked[directory]

    def _own(self, path: Path) -> set[str]:
        """`path`'s own names in the tree: as the rewrite reaches it, and its real path."""
        names = {posix_path(os.path.relpath(path, self._root))}
        real = Path(os.path.realpath(path))
        if real.is_relative_to(self._root):
            names.add(real.relative_to(self._root).as_posix())
        return names

    def _new(self, path: Path) -> bool:
        """Whether the base lacks `path`, which the checkout holds: one the window added, or
        a directory every file below which it added, below which it deleted none, and none
        of whose directories is empty, as git adds no empty one."""
        if self._names(path) & self._added:
            return True
        own = self._own(path)
        if not own & self._adding or own & self._held:
            return False
        for top, dirs, files in os.walk(path):
            if not dirs and not files:
                return False
            # git names a file by its real directory, and a link to a directory is a file
            # to it, which os.walk does not walk into
            real = Path(os.path.realpath(top))
            leaves = [*files, *(d for d in dirs if os.path.islink(os.path.join(top, d)))]
            if any(
                posix_path(os.path.relpath(real / leaf, self._root)) not in self._added
                for leaf in leaves
            ):
                return False
        return True

    def is_file(self, path: Path) -> bool:
        names = self._names(path)
        return bool(names & self._deleted) or (path.is_file() and not names & self._added)

    def is_dir(self, path: Path) -> bool:
        return bool(self._own(path) & self._held) or (path.is_dir() and not self._new(path))

    def entries(self, directory: Path, keep: Callable[[str], bool]) -> Iterator[tuple[str, bool]]:
        # what the window deleted there reads as it was; a checkout entry the base lacks
        # (`_new`) is left out, each read as it is asked for: `_new` reads an entry's
        # names, a read a listing of a large directory would pay for every entry
        deleted: dict[str, bool] = {}
        for name in self._own(directory):
            prefix = _prefix(name)
            for path in self._deleted:
                if path.startswith(prefix):
                    first, below, _ = path[len(prefix) :].partition("/")
                    deleted[first] = not below
        held = set(os.listdir(directory)) if directory.is_dir() else set()
        names = sorted(filter(keep, held | deleted.keys()))
        return (
            (name, deleted[name] if name in deleted else self.is_file(directory / name))
            for name in names
            if name in deleted or not self._new(directory / name)
        )


def _nearest_above(path: str, project: str, manifests: frozenset[str]) -> bool:
    """Whether `path` is a `package.json` in a directory above `project`'s that is the
    nearest one to it at the base or at the head: none of `manifests`, those the head holds
    (`manifests_above`), lies between. TypeScript reads a file's `type`, `imports` and
    self-named `exports` from its nearest `package.json`. `path` counts where the head
    lacks it, as the one nearest at the base; one between that the base lacks is the
    window's too, and the nearest of those selects the member at the head."""
    path = posix_path(path)
    scope, directory = Path(project_scope(project)), Path(path).parent
    if Path(path).name != "package.json" or directory == Path("."):
        return False
    if directory not in scope.parents:
        return False
    nearer = [scope, *scope.parents[: scope.parents.index(directory)]]
    return not any(f"{d.as_posix()}/package.json" in manifests for d in nearer)


def select_projects_for_delta(
    projects: list[str],
    changed_paths: list[str],
    extended: ExtendedConfigs = _NOTHING_EXTENDED,
    hubs: frozenset[str] = frozenset(),
    missing: frozenset[str] = frozenset(),
    manifests: frozenset[str] = frozenset(),
) -> list[str]:
    """Projects to index for this window. Shared config/lockfile changes, changes to an
    umbrella config the member list is read from (`hubs`, `umbrella_configs`), and changes
    to a config a project reads besides its own, a tsconfig or a jsconfig: one a
    reference reads it through, or one any of them extends, or still names after it was
    deleted (`extended`, `extended_configs`), keep the full set, as does any change
    but a TypeScript source when the walk could not follow an entry. A TypeScript path
    that no named project owns keeps the full set when the window also selects a
    project or changes a manifest, a lockfile, a tsconfig or a jsconfig, and selects none
    when the window holds nothing else: the merge would drop it from every member's
    index.

    A member selected for its own config selects each member whose config shares its
    directory: a file there may be either's, and the merge reads a file's document only
    from the members that ran (`rebuilt_by`), so one the changed config dropped would
    keep its rows while a sibling that did not run still owns it.

    A changed `package.json` above a member's directory selects the member where it is
    the nearest one to that directory at either end of the window (`_nearest_above`,
    `manifests`), as its own does: it decides the `type` and `imports` of the files there.

    A selected member the tree does not hold (`missing`: its config deleted, or never
    there) owns nothing, as the harness assigns ownership, so its files fall to the most
    specific members in the tree whose directory holds its own (`_heirs`): those rebuild
    for it, as `app` does when the window deletes `app/worker/build.json`, though no
    tsconfig of `app` changed.

    A non-TypeScript, non-config change inside a member (a README, for
    example) does not select that member.
    """
    if not projects:
        return []
    if any(
        is_shared_change(path) or posix_path(path) in hubs or extended.changes(path)
        for path in changed_paths
    ):
        return list(projects)
    selected = [
        project
        for project in projects
        if any(
            (project_owns(project, path) and is_index_trigger(path))
            # a member named by a config file: its own change is its own,
            # whatever the file is named — discovery made it a member
            or posix_path(path) == _member_stop_config(project)
            or _nearest_above(path, project, manifests)
            for path in changed_paths
        )
    ]
    unowned_ts = [
        path
        for path in changed_paths
        if is_typescript_path(path) and not any(project_owns(project, path) for project in projects)
    ]
    if unowned_ts and (selected or any(is_project_config_change(path) for path in changed_paths)):
        # The converter reads definition kinds from the members it is given, so a
        # narrower set would write fewer `calls` edges for the owned files than the
        # full set does; an unowned manifest or config rebuilds every member, as before.
        return list(projects)
    scopes = {project_scope(project) for project in selected}
    present = [project for project in projects if project not in missing]
    for project in selected:
        if project in missing:
            scopes |= {project_scope(heir) for heir in _heirs(project, present)}
    return [project for project in projects if project_scope(project) in scopes]


def _heirs(project: str, present: list[str]) -> list[str]:
    """The members of `present` whose directory holds `project`'s, the most specific
    ones: those that own its files once it is gone, as the merge prefers an owner."""
    scope = project_scope(project)
    holders = [other for other in present if project_owns(other, scope)]
    best = max((scope_specificity(other) for other in holders), default=0)
    return [other for other in holders if scope_specificity(other) == best]


def _in_tree(checkout: Path, project: str) -> bool:
    """Whether the checkout holds `project`, a config file or a directory, as the
    harness tests a member before it indexes it."""
    path = checkout / project
    return path.is_file() or path.is_dir()


class Takeover(NamedTuple):
    """What the configs a window changes or deletes leave to other projects (`taken_over`):
    the `projects` that rebuild for it, and the tracked files it leaves to a project whose
    config scip-typescript refuses (`refused`), whose documents no run gives."""

    projects: set[str]
    refused: set[str]


def _tracked_sources(checkout: Path | None) -> list[str]:
    """The TypeScript files git tracks at the head (`_tracked_paths`), sorted. A file the
    head commit does not hold has no rows to keep or rebuild: one the window deleted,
    which tsc keeps in the list of a `files` entry that names it, is retired, and one on
    disk that git does not track holds none."""
    if checkout is None:
        return []
    return sorted(path for path in _tracked_paths(checkout) or [] if is_typescript_path(path))


def _holders(path: str, by_directory: dict[str, set[str]]) -> set[str]:
    """The projects of `by_directory`, keyed by the directory each holds (`project_scope`),
    whose directory holds `path` (`project_owns`)."""
    return {name for up in PurePosixPath(path).parents for name in by_directory.get(str(up), ())}


def _by_directory(projects: Iterable[str]) -> dict[str, set[str]]:
    """`projects` keyed by the directory each holds (`project_scope`), for `_holders`."""
    out: dict[str, set[str]] = {}
    for project in projects:
        out.setdefault(project_scope(project), set()).add(project)
    return out


def _unbuilt(
    tracked: list[str], owner_of: dict[str, str], failing: set[str], unparsed: set[str]
) -> list[str]:
    """The files of `tracked` (`_tracked_sources`) that a project of `failing`, whose config
    scip-typescript refuses, can own: each that such a project owns (`owner_of`), and each
    no file list holds in the directory of one of `unparsed`, whose config the oracle could
    not parse and so gives no list."""
    scopes = _by_directory(unparsed)
    return [
        path
        for path in tracked
        if (
            owner_of[path] in failing
            if path in owner_of
            else bool(scopes and _holders(path, scopes))
        )
    ]


def _generated_members(tree: _Tree, checkout: Path | None, projects: Iterable[str]) -> list[str]:
    """The members of `projects` the harness indexes through a config the tree does not
    hold (`run_typescript_delta.sh`): a directory of the checkout with no tsconfig.json,
    for which it generates a config whose wildcards include its TypeScript files as tsc
    reads them, which leaves out, among others, a `.js` or `.d.ts` file beside a `.ts` one
    of its name, a `*.min.js` file, a dot-prefixed name, a nested node_modules and an
    upper-case suffix; or one with a tsconfig.json the tree does not read, which it
    indexes as it is: one git does not track, or one below a dot-prefixed directory or a
    node_modules, that no reference or `extends` names (`load_tree`). The run of such a
    member can emit a file of its directory that no file list holds, and the merge keeps
    that document; one no such run emits is retired once each of them ran (`rebuilt_by`).
    A file such a config lists outside its directory is not known as the member's."""
    if checkout is None:
        return []
    return [
        project
        for project in projects
        if (checkout / project).is_dir() and tree.entry(_member_config(project, checkout)) is None
    ]


def _trees_at(checkout: Path, commit: str, directories: Collection[str]) -> set[str]:
    """The `directories` that `commit` holds as a directory, each read as a path from the
    root (`commit:<path>`) by one `git cat-file --batch-check`, not as a pathspec, which
    reads a name such as `:!y` as git's magic: a link, a file or nothing is none. One the
    batch input cannot name counts as held: one holding a newline, which ends its line, or
    ending in a carriage return, which git strips before it."""
    held = {d for d in directories if "\n" in d or d.endswith("\r")}
    asked = sorted(set(directories) - held)
    if not asked:
        return held
    names = ["" if directory == "." else directory for directory in asked]
    payload = b"".join(os.fsencode(f"{commit}:{name}") + b"\n" for name in names)
    out = _git_out(checkout, "cat-file", "--batch-check", stdin=payload).split(b"\n")
    for directory, line in zip(asked, out, strict=False):
        kind, _, rest = line.partition(b" ")  # `<object> tree <size>`, or `<name> missing`
        if _OBJECT_ID.fullmatch(kind) and rest.startswith(b"tree "):
            held.add(directory)
    return held


def taken_over(
    tree: _Tree,
    checkout: Path | None,
    projects: list[str],
    changed_paths: Iterable[str],
    base: str | None = None,
) -> Takeover:
    """The projects of the ownership pool (`ownership_of`) that can own at the head a file
    that a project whose config the window changes or deletes owned at the base: a config
    that stops listing a file, or one that goes, leaves the file to the next of its holders
    wherever it lies, and the merge reads its document from that project's run alone
    (`rebuilt_by`). Such a config is a tsconfig or a jsconfig, or a member's own config
    whatever it is named, of a project the pool holds, or the config of such a project
    that a link stands for where the window changes what the link leads to, or a link on
    the way, alone (`_linked_configs`); one of no project there, such as
    `tools/tsconfig.json` that nothing references, owned no file at the base either, as a
    project leaves the pool only with a config that goes, a reference dropped, or a hub,
    `extends` or link change that rebuilds every member. With `base`, the configs are read
    there (`_listed_at`): one the base does not hold owned nothing, but a member's, of a
    member named by its config or of a directory the base holds, which the harness may have
    indexed there through one git did not track, may list any file, and each project the
    references they name there reach that the pool no longer holds counts too, as it took
    the files it owned out of the pool. A file counts where such a project, as a clean
    holder, comes before the file's owner at the head (`_owner_rank`), among the files
    below the paths its base config, with the configs its relative `extends` entries name
    there, can list them under (`_base_paths`); where those are unknown, as without `base`
    or behind an `extends` the base holds unread, any file: each file outside its directory
    that its owner's does not hold either and whose owner `_holder_order` puts after it. A
    config the base holds that is not read there names every project of the pool, as the
    references it named are unknown. A project whose config holds a diagnostic, or one the
    tree holds and could not parse, is never taken: scip-typescript refuses its config,
    so its run would fail, failing the pass where the run is shared or every member
    failed. Each tracked file below a changed config's paths that such a project can own
    at the head (`_unbuilt`), but one the config's own project owns, is `refused`: no run
    gives its document, so it keeps the rows the project that listed it at the base built,
    and the delta lists it as skipped, marked stale until a project that can index it
    does. Where those paths are unknown, or a base config is not read, each such file is
    refused, as the project could have listed any of them. A project the tree does not
    hold, a generated config or a reference to nothing, is not refused so. A member the
    harness indexes through a config the tree does not hold (`_generated_members`) is
    taken for each tracked file below those paths in its directory that no file list
    holds at the head: its run gives the file's document where its config includes the
    file, and the window retires one no such run emits. The owned files are sorted once,
    so each such project reads the files below its own paths and the owners of a file
    their own directory does not hold."""
    stops = {_member_stop_config(project) for project in projects}
    changed = list(dict.fromkeys(map(posix_path, changed_paths)))
    configs = [path for path in changed if _config_named(path) or path in stops]
    names = _ownership_pool(tree, checkout, projects) if changed else {}
    configs += _linked_configs(checkout, names.values(), set(changed))
    if not configs:
        return Takeover(set(), set())
    givers = {project: path for path in configs if (project := _config_project_name(path)) in names}
    if not givers:
        return Takeover(set(), set())
    listed: dict[str, list[str] | None] = dict.fromkeys(givers)
    unparsed = {n for n, c in names.items() if (e := tree.entry(c)) is not None and not e["parsed"]}
    errored = _errored(tree, names)
    failing = errored | unparsed
    owner_of = _owners_for_pool(tree, checkout, names)
    generated = [
        project_identity(p, checkout) for p in _generated_members(tree, checkout, projects)
    ]
    tracked = _tracked_sources(checkout) if failing or generated else []
    unbuilt = _unbuilt(tracked, owner_of, failing, unparsed)
    # each tracked file no list holds, with the members whose runs can emit it
    scopes = _by_directory(generated)
    unlisted = (
        {p: held for p in tracked if p not in owner_of and (held := _holders(p, scopes))}
        if scopes
        else {}
    )
    unheld = list(unlisted)  # sorted, as `tracked` is
    if base and checkout is not None:
        found = _listed_at(checkout, base, givers, names)
        if found is None:
            return Takeover(set(names) - failing, set(unbuilt))
        listed = found
        if missing := givers.keys() - found.keys():
            # a member whose config the base does not hold may have run there through one git
            # did not track, which can list any file, as a base config that is not read: a
            # member named by its config, or a directory the base holds
            folders = {project_identity(p, checkout) for p in projects if (checkout / p).is_dir()}
            files = {project_identity(p, checkout) for p in projects} - folders
            for giver in (missing & files) | _trees_at(checkout, base, missing & folders):
                listed[giver] = None
    order = {name: _holder_order(name) for name in {*owner_of.values(), *listed}}
    paths = sorted(owner_of)
    anywhere = {owner for path, owner in owner_of.items() if not project_owns(owner, path)}
    taken: set[str] = set()
    refused: set[str] = set()

    def leave(giver: str, directory: str) -> None:
        # the files below `directory` that `giver` leaves and no clean list holds: refused
        # (`_unbuilt`), or each member taken whose config the tree lacks (`unlisted`)
        left = unbuilt if directory == "." else _in_or_below(unbuilt, directory)
        refused.update(path for path in left if owner_of.get(path) != giver)
        for path in unheld if directory == "." else _in_or_below(unheld, directory):
            taken.update(unlisted[path] - {giver})

    for giver, below in listed.items():
        for directory in [project_scope(giver)] if below is None else below:
            for path in paths if directory == "." else _in_or_below(paths, directory):
                owner = owner_of[path]
                held = _owner_rank(owner, path, owner in errored)
                if owner != giver and _owner_rank(giver, path, False) < held:
                    taken.add(owner)
            leave(giver, directory)
        if below is None:
            taken.update(
                owner for owner in anywhere if owner != giver and order[giver] < order[owner]
            )
            leave(giver, ".")
    return Takeover(taken - failing, refused)


def _linked_configs(checkout: Path | None, configs: Iterable[str], changed: set[str]) -> list[str]:
    """Of `configs`, those whose resolution passes one of `changed`, a link on the way or
    the file one leads to (`_reported_names`): a window that changes `app/tsconfig.src.json`
    alone, which `app/tsconfig.json` links to, changes the config of `app`."""
    if checkout is None or not changed:
        return []
    root = checkout.resolve()
    return [
        config
        for config in dict.fromkeys(configs)
        if config not in changed and _reported_names(checkout / config, checkout, root) & changed
    ]


def _listed_at(
    checkout: Path, base: str, configs: dict[str, str], names: dict[str, str]
) -> dict[str, list[str] | None] | None:
    """For each project of `configs`, each with its config, whose config `base` holds,
    and each project the `references` of those configs there reach that `names`, the
    head's ownership pool, does not hold, the paths below which its config at the base
    lists files (`_base_paths`), with what the links the base holds lead them to
    (`_through_links`), None where they can lie anywhere: a project the pool still holds
    keeps what it owned, unless its own config changed. None for all where such a config
    is not read there (`_BaseConfigs`): the references it named are unknown."""
    at_base = _BaseConfigs(checkout, base)
    listed: dict[str, list[str] | None] = {}
    level, seen = dict(configs), set(configs.values())
    while level:
        at_base.read(level.values())
        if any(config in at_base.unknown for config in level.values()):
            return None
        at_base.read_extended(level.values())
        following: dict[str, str] = {}
        for project, config in level.items():
            if (data := at_base.held.get(config)) is None:  # the project owned nothing
                continue
            listed[project] = _base_paths(at_base, config)
            references = data.get("references")
            for item in references if isinstance(references, list) else []:
                if (rel := _reference_path(item)) is None:
                    continue
                path = posix_path(os.path.normpath(os.path.join(_config_dir(config), rel)))
                if os.path.isabs(path) or path == ".." or path.startswith("../"):
                    continue
                referenced = _member_config(path, checkout)
                if (named := _config_project_name(referenced)) not in names:
                    if referenced not in seen:
                        seen.add(referenced)
                        following[named] = referenced
        level = following
    if any(below for below in listed.values()):
        tree = _tree_at(checkout, base, set())
        targets = dict(_read_blobs(checkout, list(tree.links.values())))
        links = {name: targets[oid].decode("utf-8", "replace") for name, oid in tree.links.items()}
        for project, below in listed.items():
            if below:
                listed[project] = _through_links(below, links)
    return listed


def _through_links(paths: list[str], links: dict[str, str]) -> list[str] | None:
    """`paths`, with the tree path each leads to through the links on its way, and the
    target of each link below one, in turn (`_resolved`), each once, none below another
    (`_outermost`): a project lists a file below a link's target as it lists it below the
    link. None where a link leads out of the tree or past 40 links."""
    names = sorted(links)
    out, todo = set(paths), list(paths)
    while todo:
        path = todo.pop()
        reached = [path if path == "." else _resolved(path, links)]
        below = names if path == "." else _in_or_below(names, path)
        reached += [_resolved(link, links) for link in below]
        for target in reached:
            if target is None:
                return None
            if (target := target or ".") not in out:
                out.add(target)
                todo.append(target)
    return _outermost(out)


def _outermost(paths: Iterable[str]) -> list[str]:
    """`paths` once each, without one below another of them, sorted."""
    kept = set(paths)
    if "." in kept:
        return ["."]
    return sorted(
        path for path in kept if not any(str(up) in kept for up in PurePosixPath(path).parents)
    )


class _BaseConfigs:
    """The configs a window's base holds, as `_listed_at` reads them, each read once and
    in batches, keyed by its checkout-relative path, or its absolute one outside the
    checkout: `held`, the JSON object of each read; `unknown`, each not read, one past the
    read limit (`_BASE_CONFIG_LIMIT`), one whose links lead out of the tree, to nothing or
    round in a loop (`_followed_at`), or one whose syntax error leaves no JSON as `jsonc`
    reads it, though tsc 5.9.3 reads what it parses of such a config (TS1005); and
    `absent`, each the base holds no file at. A path the base's tree holds no file at is
    read in the checkout where it holds one git does not track, as a package installed in
    node_modules stays as it was without a lockfile change, which rebuilds every member,
    and where a link there leads to a tracked file, that file at the base; one the head's
    commit holds, which the window added, is absent. `data` and `extended` are the reads
    `_file_specs` makes there."""

    def __init__(self, checkout: Path, base: str) -> None:
        self.root, self._base = Path(os.path.realpath(checkout)), base
        self.memo: _ParentReads = {}
        self.held: dict[str, dict[str, Any]] = {}
        self.unknown: set[str] = set()
        self.absent: set[str] = set()

    def read(self, paths: Iterable[str]) -> None:
        """Read each of `paths` not read yet."""
        known = self.held.keys() | self.unknown | self.absent
        if not (wanted := sorted(set(paths) - known)):
            return
        inside = [path for path in wanted if not os.path.isabs(path)]
        found, unread = _followed_at(self.root, self._base, inside) if inside else ({}, set())
        self.unknown |= unread
        sizes = _sizes_at(self.root, list(dict.fromkeys(found.values())))
        small = [oid for oid, size in sizes.items() if size <= _BASE_CONFIG_LIMIT]
        blobs = dict(_read_blobs(self.root, small))
        for path, oid in found.items():
            self._hold(path, blobs.get(oid))
        self._read_untracked([path for path in wanted if path not in found and path not in unread])

    def _read_untracked(self, paths: list[str]) -> None:
        """Read each of `paths`, which the base's tree holds no file at, in the checkout."""
        on_disk = [path for path in paths if (self.root / path).is_file()]
        self.absent.update(path for path in paths if path not in on_disk)
        real = {path: self._key(Path(os.path.realpath(self.root / path))) for path in on_disk}
        linked = {path: to for path, to in real.items() if to != path and not os.path.isabs(to)}
        self.read(linked.values())
        for path, to in linked.items():
            if to in self.held:
                self.held[path] = self.held[to]
            else:
                (self.unknown if to in self.unknown else self.absent).add(path)
        plain = [path for path in on_disk if path not in linked]
        inside = [path for path in plain if not os.path.isabs(path)]
        added, _ = _followed_at(self.root, "HEAD", inside) if inside else ({}, set())
        for path in plain:
            if path in added:
                self.absent.add(path)
                continue
            file, data = self.root / path, None
            with contextlib.suppress(OSError):  # one that cannot be read is unknown
                data = file.read_bytes() if file.stat().st_size <= _BASE_CONFIG_LIMIT else None
            self._hold(path, data)

    def _hold(self, path: str, data: bytes | None) -> None:
        """Hold the config at `path` read from `data`, unknown where none was read."""
        try:
            if data is not None:
                self.held[path] = load_tsconfig(Path(path), data)
                return
        except ValueError:
            pass
        self.unknown.add(path)

    def read_extended(self, paths: Iterable[str]) -> None:
        """Read each file the `extends` entries of the configs of `paths` can name, and
        those of the configs read so, round by round."""
        todo = list(paths)
        while todo:
            named = [
                candidate
                for path in todo
                if path in self.held
                for spec in _extends_entries(self.held[path])
                for candidate in self._named(path, spec) or []
            ]
            before = set(self.held)
            self.read(named)
            todo = [path for path in self.held if path not in before]

    def data(self, config_file: Path) -> dict[str, Any] | None:
        """The JSON object of the config at `config_file`, None where it is not held."""
        return self.held.get(self._key(config_file))

    def extended(self, config_file: Path, spec: str) -> list[Path] | None:
        """The config the `extends` entry `spec` of the config at `config_file` names at
        the base, as `_extended_files` finds one: the first of the files it can name that
        exists, or none where none does, as tsc then reports TS5083 and builds without
        it. None where that file is not read, or where the entry resolves through a bare
        `imports` target (`_unfollowed`)."""
        if (named := self._named(self._key(config_file), spec)) is None:
            return None
        for candidate in named:
            if candidate in self.held:
                return [self.root / candidate]
            if candidate not in self.absent:
                return None
        return []

    def _named(self, path: str, spec: str) -> list[str] | None:
        """The files the `extends` entry `spec` of the config at `path` can name, in the
        order TypeScript tries them: a path's (`_extends_candidates`), or the one a
        package name resolves to through the checkout's node_modules and manifests
        (`_extended_files`), which a lockfile change, rebuilding every member, moves."""
        config_file = self.root / path
        files: list[Path] | None
        if _names_a_file(spec.replace("\\", "/")):
            files = _extends_candidates(config_file, spec)[0]
        else:
            files = _extended_files(config_file, spec, self.memo)
        if files is None:
            return None
        return [self._key(file) for file in files]

    def _key(self, path: Path) -> str:
        """`path` checkout-relative, or as it is outside the checkout."""
        rel = os.path.relpath(path, self.root)
        return str(path) if rel == ".." or rel.startswith("../") else posix_path(rel)


def _extends_entries(data: dict[str, Any]) -> list[str]:
    """The string entries of a config's `extends`, one or a list."""
    extends = data.get("extends")
    entries = [extends] if isinstance(extends, str) else extends
    return (
        [entry for entry in entries if isinstance(entry, str)] if isinstance(entries, list) else []
    )


def _base_paths(at_base: _BaseConfigs, config: str) -> list[str] | None:
    """The checkout-relative paths below which the config at `config` lists its files at
    the base, by the `files` and `include` the compiler reads for it there (`_file_specs`
    over `at_base`), an extended config's resolved from its own directory, or from the
    config's under `${configDir}`, and its own directory where it reads neither (`**/*`):
    the file a `files` entry names, which tsc lists as it names it, and an `include`
    entry's directory (`_spec_directory`), each once and none below another
    (`_outermost`). None where they can lie anywhere, as where a config of the chain is not
    read. A path outside the checkout holds no file of the checkout."""
    config_file = at_base.root / config
    specs = _file_specs(config_file, frozenset({config_file}), at_base.memo, at_base)
    if specs is None or not all(isinstance(entries, list) for entries, _ in specs.values()):
        return None
    if not specs:
        return [_config_dir(config)]
    out = []
    for key, (entries, declared) in specs.items():
        for entry in (e for e in entries if isinstance(e, str)):
            if key == "files":
                directory, name = _spec_path(entry, declared, config_file.parent)
                named = Path(os.path.normpath(directory / name))
            else:
                named = _spec_directory(key, entry, declared, config_file.parent)
            rel = os.path.relpath(named, at_base.root)
            if rel != ".." and not rel.startswith("../"):
                out.append(posix_path(rel))
    return _outermost(out)


def members_listing(
    tree: _Tree,
    checkout: Path,
    projects: list[str],
    changed_paths: list[str],
    owners: Collection[str] = (),
) -> list[str]:
    """The members whose runs emit a changed source's document as the merge keeps it, or
    that of a file one of `owners` owns (`taken_over`): the document comes from the
    project `ownership_of` names, wherever the file lies, and the plan says which members
    run that project (`ProjectRun.emitter`). Also those a run of which compiles a file a
    changed `package.json` is the nearest one to (`_scoped_runs`). The directory rule,
    `select_projects_for_delta`, reads neither, and a config may list a file from
    anywhere."""
    owner_of = ownership_of(tree, checkout, projects)
    wanted = {
        *owners,
        *(owner_of.get(posix_path(path)) for path in changed_paths if is_typescript_path(path)),
    }
    runs, merge = plan_project_runs(checkout, projects, tree=tree)
    scoped = _scoped_runs(tree, checkout, runs, changed_paths)
    emitting = {
        member
        for index, member in merge
        if index in scoped or project_identity(runs[index].emitter, checkout) in wanted
    }
    # the plan holds no run of a member the harness indexes through a config it generates
    emitting.update(
        member
        for member in _generated_members(tree, checkout, projects)
        if project_identity(member, checkout) in wanted
    )
    return [project for project in projects if project in emitting]


def _scoped_runs(
    tree: _Tree, checkout: Path, runs: list[ProjectRun], changed_paths: Iterable[str]
) -> set[int]:
    """The indexes of `runs` that compile a file one of `changed_paths` is the nearest
    `package.json` to at either end of the window, wherever the file lies: the compiler
    resolves the file's `#` imports and its package's own name by that manifest and reads
    its `type` there, as `_nearest_above` reads for a member's own directory. The files are
    those the run's config lists, or a generated config's own (`residual_files`), each at
    the path it lists: one below a link to a directory has the manifest the link leads to
    (`_reported_names`), and one in a `node_modules` the manifests above that too (tsc
    5.9.3, `getPackageScopeForPath`). A run whose config scip-typescript refuses counts for
    none, as it would fail (`taken_over`)."""
    manifests = {p for p in map(posix_path, changed_paths) if Path(p).name == "package.json"}
    if not manifests:
        return set()
    root = checkout.resolve()

    @functools.cache
    def scoped(directory: PurePosixPath) -> bool:
        manifest = checkout / directory / "package.json"
        if not manifests.isdisjoint(_reported_names(manifest, checkout, root)):
            return True  # the nearest at the head, or at the base where the head lacks it
        if directory == directory.parent or os.path.isfile(manifest):
            return False
        return scoped(directory.parent)

    def files(run: ProjectRun) -> Iterable[str]:
        entry = tree.entry(_member_config(run.emitter, checkout))
        if entry is None or not entry["parsed"] or entry["errors"]:
            return ()
        return entry["fileNames"] if run.residual_files is None else run.residual_files

    return {
        index
        for index, run in enumerate(runs)
        if any(scoped(PurePosixPath(name).parent) for name in files(run))
    }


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
    path = Path(os.path.normpath(os.path.join(checkout, root)))
    return path / "tsconfig.json" if path.is_dir() else path


def _checkout_rel(checkout: Path, path: Path) -> str:
    """`path` as a checkout-relative key of the oracle tree. The tree is keyed
    against the resolved checkout (`load_tree` resolves it before the oracle
    runs), so resolve the checkout too: under a symlinked checkout (macOS
    `/tmp`, a linked workdir) an unresolved `relative_to` raises on the
    resolved path and the caller reads a tree it does not key."""
    base = Path(os.path.realpath(str(checkout)))
    for candidate in (path.resolve(), path):
        try:
            return posix_path(str(candidate.relative_to(base)))
        except ValueError:
            continue
    return posix_path(str(path))


def _walk_references(
    checkout: Path, tree: _Tree, root: str, seen: set[str]
) -> Iterator[tuple[str, bool]]:
    """Yield (project, has references) in the order scip-typescript 0.4.0
    indexes them for one target: references first, depth first, each argument
    string once per process. The oracle's parsed references drive the walk."""
    if root in seen:
        return
    seen.add(root)
    config = _indexer_config(checkout, root)
    rel = _checkout_rel(checkout, config)
    entry = tree.entry(rel)
    if entry is None or not entry["parsed"]:
        # a config the oracle did not read is run as it is, one that is absent is skipped
        if entry is not None or config.is_file():
            yield root, False
        return
    references = [_reference_project(rel, ref) for ref in entry["projectReferences"]]
    for reference in references:
        yield from _walk_references(checkout, tree, os.path.join(str(checkout), reference), seen)
    if entry["declaresFiles"] or not references:
        yield root, bool(references)


def _files_stay_in(tree: _Tree, checkout: Path, config: Path) -> bool:
    entry = tree.entry(_checkout_rel(checkout, config))
    if entry is None or not entry["parsed"] or entry["errors"]:
        return False
    directory = _checkout_rel(checkout, config.parent)
    return all(
        _under(directory, name) for name in [*entry["fileNames"], *entry["wildcardDirectories"]]
    )


def _merge_can_keep(
    tree: _Tree, checkout: Path, config: Path, member: str, known: list[str]
) -> bool:
    if not config.is_relative_to(checkout):
        return True
    config_identity = _config_project_name(_checkout_rel(checkout, config))
    if config_identity not in {project_identity(other, checkout) for other in known}:
        # A referenced project no member names is indexed only through this
        # member's closure: its documents are the closure's own and must run,
        # even when they all lie under the referenced project's directory.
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


def plan_project_runs(
    checkout: Path,
    targets: list[str],
    known: list[str] | None = None,
    tree: _Tree | None = None,
) -> tuple[list[ProjectRun], list[tuple[int, str]]]:
    """Runs for each project in the targets' reference closures, and the merge
    order: (run index, member) for every project each member's own process
    would have indexed, in that order, so the merge keeps the same documents.
    A residual member runs a generated config over its owned files and still
    walks its own references, so a referenced project is never skipped because
    a child owns part of the parent."""
    checkout = Path(os.path.abspath(checkout))
    known = targets if known is None else known
    tree = tree if tree is not None else load_tree(checkout)
    member_of = {_indexer_config(checkout, target): target for target in targets}
    runs: list[ProjectRun] = []
    own_config: list[bool] = []
    run_of: dict[Path, int] = {}
    merge: list[tuple[int, str]] = []

    def add_run(
        config: Path,
        target_of_run: str,
        emitter: str,
        own: bool,
        drop: bool,
        residual,
        member_owned: bool,
    ) -> int:
        if config not in run_of:
            run_of[config] = len(runs)
            runs.append(
                ProjectRun(
                    target_of_run,
                    config,
                    drop_references=drop,
                    own=own,
                    emitter=emitter,
                    residual_files=residual,
                )
            )
            own_config.append(member_owned)
        return run_of[config]

    for target in targets:
        residual = _residual_files(tree, checkout, known, target)
        target_config = _indexer_config(checkout, target)
        if residual is not None:
            if not target_config.is_file():
                continue
            index = add_run(target_config, target, target, False, False, tuple(residual), False)
            merge.append((index, target))
            for root, has_references in _walk_references(checkout, tree, target, set()):
                config = _indexer_config(checkout, root)
                if config == target_config:
                    continue
                if not _merge_can_keep(tree, checkout, config, target, known):
                    continue
                target_of_run = member_of.get(config, root)
                run = _project_run(checkout, target_of_run, config, has_references)
                index = add_run(
                    config,
                    target_of_run,
                    target_of_run
                    if config in member_of
                    else _emitting_project(checkout, config, root),
                    config in member_of and not run.drop_references,
                    run.drop_references,
                    None,
                    config in member_of,
                )
                merge.append((index, target))
            continue
        for root, has_references in _walk_references(checkout, tree, target, set()):
            config = _indexer_config(checkout, root)
            if not _merge_can_keep(tree, checkout, config, target, known):
                continue
            target_of_run = member_of.get(config, root)
            run = _project_run(checkout, target_of_run, config, has_references)
            index = add_run(
                config,
                target_of_run,
                target_of_run if config in member_of else _emitting_project(checkout, config, root),
                config in member_of and not run.drop_references,
                run.drop_references,
                None,
                config in member_of,
            )
            merge.append((index, target))
    readers: dict[int, set[str]] = {}
    for index, member in merge:
        readers.setdefault(index, set()).add(member)
    for index, own_project in enumerate(own_config):
        runs[index] = runs[index]._replace(
            exclusive=own_project and len(readers.get(index, ())) == 1
        )
    # a residual run (own=False) is the member's own project: not exclusive
    for index, run in enumerate(runs):
        if run.residual_files is not None:
            runs[index] = runs[index]._replace(exclusive=False)
    return runs, merge


def _project_run(checkout: Path, target: str, config: Path, has_references: bool) -> ProjectRun:
    drop = has_references and config.name != "jsconfig.json" and config.is_relative_to(checkout)
    return ProjectRun(target, config, drop)


def _write_generated(config: Path, prefix: str, spec: dict[str, Any]) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=f".{config.name}", dir=config.parent)
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)
        raise
    try:
        with handle:
            handle.write(json.dumps(spec) + "\n")
    except BaseException:
        with contextlib.suppress(OSError):
            Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def _write_without_references(config: Path) -> Path:
    return _write_generated(config, NO_REFERENCES_PREFIX, {"extends": f"./{config.name}"})


def _config_relative_files(checkout: Path, config: Path, names: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        posix_path(os.path.relpath(os.path.join(str(checkout), name), str(config.parent)))
        for name in names
    )


def _write_root_member(config: Path, files: tuple[str, ...]) -> Path:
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


def _explicit_configs(names: list[str]) -> list[str]:
    return [posix_path(name) for name in names if posix_path(name).endswith(".json")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    discover = sub.add_parser("discover", help="print umbrella member directories")
    discover.add_argument("checkout", type=Path)
    discover.add_argument("--tree", type=Path, help="oracle tree of the pass, read or written")

    filt = sub.add_parser("filter", help="narrow projects to the delta's changed paths")
    filt.add_argument("--checkout", type=Path)
    filt.add_argument("--tree", type=Path, help="oracle tree of the pass, read or written")
    filt.add_argument(
        "--umbrella",
        action="store_true",
        help="the projects are the checkout's umbrella members (`discover`): a change to "
        "an umbrella config they are read from keeps the full set, and so does an added or "
        "deleted file that can move a member an umbrella's include covers (`covered_moved`)",
    )
    filt.add_argument(
        "--base",
        help="the window's base commit: with --umbrella, a change to a config that was an "
        "umbrella config there keeps the full set too (`hubs_at`), as does a change to a "
        "workspace package's tsconfig.json or package.json that makes it a member at one "
        "end of the window alone (`workspace_moved`); each changed manifest's name and "
        "export targets are compared with theirs there (`exports_moved`); a changed "
        "path the diff from it lists as added is an added one, and one it lists as a "
        "link at either end a changed link (`sources_moved`)",
    )
    filt.add_argument(
        "--workspace-paths",
        action="store_true",
        help="the pass writes the workspace's `paths` aliases into the members' configs "
        "(scip_ts_paths.py): a window that moves one by a file it adds or deletes or a "
        "link it changes keeps the full set (`sources_moved`), and so does one that moves "
        "the source a linked package's export resolves to without it, or under it for an "
        "export it writes no alias of, as one that moves a manifest's exports does with or "
        "without it (`exports_moved`)",
    )
    filt.add_argument("--changed-file-list", type=Path)
    filt.add_argument("--deleted-file-list", type=Path)
    filt.add_argument(
        "--refused-file-list",
        type=Path,
        help="where the tracked TypeScript files go, NUL-separated, that a config the "
        "window changes or deletes leaves to a project whose config scip-typescript "
        "refuses (`taken_over`): no run gives their documents, so the converter lists them "
        "as skipped",
    )
    filt.add_argument("projects", nargs="*")

    shared = sub.add_parser(
        "has-shared",
        help="exit 0 if the window contains a shared config or lockfile",
    )
    shared.add_argument("--changed-file-list", type=Path)
    shared.add_argument("--deleted-file-list", type=Path)

    same = sub.add_parser(
        "same-name",
        help="print the tracked files that share a directory and a name with an added or "
        "deleted TypeScript file (`same_name_files`), but those the window changed",
    )
    same.add_argument("--changed-file-list", type=Path)
    same.add_argument("--added-file-list", type=Path)
    same.add_argument("--deleted-file-list", type=Path)
    same.add_argument("--tracked-file-list", type=Path)

    plan = sub.add_parser(
        "plan",
        help="write the generated configs and print the indexer runs for member targets",
    )
    plan.add_argument("checkout", type=Path)
    plan.add_argument("--tree", type=Path, help="oracle tree of the pass, read or written")
    plan.add_argument(
        "--known-project",
        action="append",
        default=[],
        help="full member set the merge assigns ownership over (default: the targets)",
    )
    plan.add_argument("targets", nargs="*")

    config = sub.add_parser(
        "has-config",
        help="exit 0 if the window contains a package manifest, lockfile, tsconfig or "
        "jsconfig, a discovered member's own config, or a config one of them, or a "
        "project, extends or references, or adds or deletes a file or changes a link "
        "that moves an alias the paths rewrite writes, or the source a linked package's "
        "export resolves to with no alias, or one an import a package's own files make by "
        "its name, or a `#` import, resolves to",
    )
    config.add_argument("--checkout", type=Path)
    config.add_argument("--tree", type=Path, help="oracle tree of the pass, read or written")
    config.add_argument(
        "--discovered",
        action="store_true",
        help="the projects, none for a root pass, are the ones `discover` read from the "
        "checkout: a window that adds or deletes a TypeScript file that can move a member "
        "an umbrella's include covers counts (`covered_moved`)",
    )
    config.add_argument(
        "--base",
        help="the window's base commit: a changed path the diff from it lists as added is an "
        "added one, and one it lists as a link at either end a changed link",
    )
    config.add_argument(
        "--workspace-paths",
        action="store_true",
        help="the pass writes the workspace's `paths` aliases into the configs "
        "(scip_ts_paths.py): a window whose added or deleted files or changed links move "
        "one counts (`sources_moved`), and so does one that moves the source a linked "
        "package's export it writes no alias of resolves to; without it, one that moves "
        "the source any linked package's export resolves to",
    )
    config.add_argument("--changed-file-list", type=Path)
    config.add_argument("--deleted-file-list", type=Path)
    config.add_argument(
        "projects",
        nargs="*",
        help="the projects the pass indexes, so an explicit member config named something "
        "but tsconfig* or jsconfig* (build.json) counts as its member's change",
    )

    args = parser.parse_args(argv)
    if args.cmd == "discover":
        projects = discover_umbrella_projects(args.checkout, tree_path=args.tree)
    elif args.cmd == "plan":
        # A member named by a config file is one the tree scan may never see.
        tree = load_or_build_tree(
            args.checkout, args.tree, _explicit_configs(list(args.targets) + args.known_project)
        )
        # The plan's fields are NUL-terminated: see `write_plan`.
        for record in write_plan(
            args.checkout, list(args.targets), args.known_project or None, tree
        ):
            for field in record:
                sys.stdout.buffer.write(os.fsencode(field) + b"\0")
        return 0
    elif args.cmd == "has-shared":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        return 0 if any(is_shared_change(path) for path in changed) else 1
    elif args.cmd == "same-name":
        changed = set(_read_lines(args.changed_file_list))
        tracked = [path for path in _read_lines(args.tracked_file_list) if path not in changed]
        # NUL-terminated, as `git_paths` writes the window's lists the output joins
        added_or_deleted = _read_lines(args.added_file_list) + _read_lines(args.deleted_file_list)
        for path in same_name_files(added_or_deleted, tracked):
            sys.stdout.buffer.write(path.encode("utf-8") + b"\0")
        return 0
    elif args.cmd == "has-config":
        edited, deleted = _read_lines(args.changed_file_list), _read_lines(args.deleted_file_list)
        changed = edited + deleted
        projects = list(args.projects)
        try:
            extended = _NOTHING_EXTENDED
            if args.checkout:
                extended = extended_configs(args.checkout, args.projects)
                changed = _with_links(changed, manifest_links(args.checkout, args.projects))
            counted = any(
                is_member_config_change(p, projects) or extended.changes(p) for p in changed
            )
            if not counted and args.discovered and args.checkout:
                tree = load_or_build_tree(args.checkout, args.tree, _explicit_configs(projects))
                counted = covered_moved(tree, args.checkout, args.base, edited, deleted)
            if not counted and args.checkout:
                counted = sources_moved(
                    args.checkout, args.base, edited, deleted, projects, paths=args.workspace_paths
                )
        except Exception as e:  # noqa: BLE001 — exit 1 would read as "no config changed"
            print(
                f"has-config: cannot follow the tsconfig extends chains, the package.json"
                f" links or the files the workspace's exports resolve to: {e}",
                file=sys.stderr,
            )
            return 2
        return 0 if counted else 1
    else:
        edited, deleted = _read_lines(args.changed_file_list), _read_lines(args.deleted_file_list)
        changed = edited + deleted
        tree = None
        if args.checkout is not None:
            # read once, with the members a config names: the hubs and the listing reuse it
            tree = load_or_build_tree(args.checkout, args.tree, _explicit_configs(args.projects))
        extended = (
            extended_configs(args.checkout, args.projects) if args.checkout else _NOTHING_EXTENDED
        )
        hubs: frozenset[str] = frozenset()
        moved = False
        own: frozenset[str] = frozenset()  # projects a moved own-name import is of
        taken = Takeover(set(), set())  # what a changed config leaves to other projects
        try:
            if args.umbrella and args.checkout:
                hubs = umbrella_configs(args.checkout, args.tree)
                if args.base:
                    hubs |= hubs_at(args.checkout, args.base, changed, args.projects)
            if args.checkout:
                links = manifest_links(args.checkout, args.projects)
                changed = _with_links(changed, links)
                if args.umbrella and tree is not None:
                    moved = covered_moved(tree, args.checkout, args.base, edited, deleted)
                    if args.base and not moved:
                        moved = workspace_moved(args.checkout, args.base, changed)
                if not moved:
                    # the compiler resolves a package through a workspace link in
                    # node_modules by the exports the rewrite reads, so with or without it
                    moved = exports_moved(args.checkout, args.base, changed)
                if not moved:
                    # the files the rewrite, or the compiler for an export it gives no
                    # alias, can resolve a linked package's export to, and those a package's
                    # own files can import it by, which move those files' projects alone
                    found = sources_moved_for(
                        args.checkout,
                        args.base,
                        _with_links(edited, links),  # a copy's manifest a link names
                        deleted,
                        args.projects,
                        paths=args.workspace_paths,
                    )
                    moved, own = found.aliased, found.by_name
            if tree is not None and not moved:
                # the rule below looks only at directories, and a config the window
                # changes or deletes, a member's the tree no longer holds among them, can
                # leave a file it listed to another project wherever the file lies
                taken = taken_over(tree, args.checkout, list(args.projects), changed, args.base)
        except subprocess.CalledProcessError as e:  # the base, which git cannot read
            print(f"filter: {e}: {e.stderr.decode(errors='replace').strip()}", file=sys.stderr)
            return 2
        missing = frozenset(
            project
            for project in args.projects
            if args.checkout and not _in_tree(args.checkout, project)
        )
        manifests = manifests_above(args.checkout, args.projects) if args.checkout else frozenset()
        projects = (
            list(args.projects)
            if moved
            else select_projects_for_delta(
                list(args.projects), changed, extended, hubs, missing, manifests
            )
        )
        projects += [p for p in args.projects if p in own and p not in projects]
        if tree is not None:
            # the rule above looks only at directories; see `members_listing`
            listed = members_listing(
                tree, args.checkout, list(args.projects), changed, taken.projects
            )
            projects = [p for p in args.projects if p in projects or p in listed]
        if args.refused_file_list is not None:
            refused = b"".join(os.fsencode(path) + b"\0" for path in sorted(taken.refused))
            args.refused_file_list.write_bytes(refused)
    # One NUL-terminated path per record: a member directory is a path, so a space, a
    # tab or a newline in it is a byte of the name, not a record break. The shell loads
    # the list with `mapfile -t -d ''`.
    for project in projects:
        sys.stdout.buffer.write(os.fsencode(project) + b"\0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
