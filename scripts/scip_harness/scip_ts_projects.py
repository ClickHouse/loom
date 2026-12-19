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
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Iterator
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
        if ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if j < n and text[j] in "}]":
                i += 1
                continue
        out.append(ch)
        i += 1
    return "".join(out)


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
    argv = [node, str(_ORACLE), "--configs-from-stdin"]
    if typescript:
        argv += ["--typescript", typescript]
    argv += [str(checkout)]
    payload_in = b"\0".join(os.fsencode(config) for config in configs)
    try:
        proc = subprocess.run(argv, input=payload_in, capture_output=True, check=False, timeout=900)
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

    def __init__(
        self,
        configs: dict[str, dict[str, Any]],
        fallback: str | None = None,
        typescript: str | None = None,
        members: list[str] | None = None,
        expanded: set[str] | None = None,
        fingerprint: list[list[Any]] | None = None,
    ) -> None:
        self.configs = configs
        self.fallback = fallback
        self.typescript = typescript
        self.rev: str | None = None
        self.members = members
        self.expanded = expanded
        self.fingerprint = fingerprint
        self._ownership_cache: dict[tuple[str, tuple[str, ...]], dict[str, str]] = {}
        self._extended_cache: set[str] | None = None
        self._referenced_cache: set[str] | None = None

    def entry(self, rel: str) -> dict[str, Any] | None:
        return self.configs.get(posix_path(rel))


def load_tree(
    checkout: Path,
    typescript: str | None = None,
    extra_configs: list[str] | None = None,
) -> _Tree:
    """Parse every tsconfig of the checkout once. A tree with `fallback` set is
    the conservative reading: raw JSON for references, empty file sets. A
    reference or an extends chain may name a config no tsconfig is named
    (`app/hub/build.json`, `packages/base.json`): the parsed paths name those
    files, and a second pass reads them too, so discovery and delta selection
    see them whatever their name. `extra_configs` seeds the scan with configs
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
    payload = run_oracle(checkout, paths, typescript)
    if payload is None:
        return _Tree(configs={}, fallback="the oracle could not read the tree")
    configs: dict[str, dict[str, Any]] = {}

    def absorb(records: list[Any]) -> None:
        for entry in records:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                configs[posix_path(entry["path"])] = _normalize_entry(entry)

    absorb(payload.get("configs") or [])
    for _round in range(6):
        named = {
            target
            for entry in configs.values()
            if entry["parsed"]
            for target in [*entry["projectReferences"], *entry["extendedSourceFiles"]]
            if target.endswith(".json") and target not in configs and (checkout / target).is_file()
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
    return _Tree(configs=configs, typescript=payload.get("typescript"))


def _tree_fingerprint(checkout: Path, tree: _Tree) -> list[list[Any]]:
    """Config paths and file contents the tree was read from; a persisted tree
    is rebuilt when the checkout's configs changed between steps of the pass."""
    base = Path(os.path.realpath(checkout))
    paths = set(_tsconfig_paths(base)) | set(tree.configs)
    out: list[list[Any]] = []
    for rel in sorted(paths):
        try:
            digest = hashlib.sha256((base / rel).read_bytes()).hexdigest()
        except OSError:
            digest = None
        out.append([rel, digest])
    return out


def _tree_document(tree: _Tree) -> dict[str, Any]:
    return {
        "typescript": tree.typescript,
        "fallback": tree.fallback,
        "configs": list(tree.configs.values()),
        "members": tree.members,
        "expanded": sorted(tree.expanded) if tree.expanded is not None else None,
        "fingerprint": tree.fingerprint,
    }


def save_tree(tree: _Tree, path: Path) -> None:
    """Persist one oracle tree so later steps of the pass read it, not node."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(_tree_document(tree)), encoding="utf-8")
    tmp.replace(path)


def read_tree_file(path: Path) -> _Tree | None:
    """The persisted tree at `path`, or None when it is absent or unreadable."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("configs"), list):
        return None
    configs: dict[str, dict[str, Any]] = {}
    for entry in payload["configs"]:
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            configs[posix_path(entry["path"])] = _normalize_entry(entry)
    members = payload.get("members")
    expanded = payload.get("expanded")
    fingerprint = payload.get("fingerprint")
    return _Tree(
        configs=configs,
        fallback=payload.get("fallback") if isinstance(payload.get("fallback"), str) else None,
        typescript=payload.get("typescript"),
        members=[posix_path(str(m)) for m in members] if isinstance(members, list) else None,
        expanded={posix_path(str(p)) for p in expanded} if isinstance(expanded, list) else None,
        fingerprint=fingerprint if isinstance(fingerprint, list) else None,
    )


def load_or_build_tree(
    checkout: Path,
    tree_path: Path | None = None,
    typescript: str | None = None,
    extra_configs: list[str] | None = None,
) -> _Tree:
    """Read the pass's persisted tree, or run the oracle once and persist it.
    A tree whose config fingerprint no longer matches the checkout (a config
    changed between steps) is rebuilt rather than reused stale."""
    if tree_path is not None:
        saved = read_tree_file(tree_path)
        if (
            saved is not None
            and saved.fingerprint is not None
            and saved.fingerprint == _tree_fingerprint(checkout, saved)
        ):
            return saved
    tree = load_tree(checkout, typescript, extra_configs)
    tree.fingerprint = _tree_fingerprint(checkout, tree)
    if tree_path is not None:
        save_tree(tree, tree_path)
    return tree


def _base_archive_paths(checkout: Path, base_rev: str) -> list[str] | None:
    """Archive pathspecs for what the BASE reading needs, computed from the
    BASE tree's own `ls-tree` (a suffix present only at BASE still gets its
    pattern): suffixes BASE tracks (git archive fails on a matching-less
    pattern), plus tracked symlinks so includes through a link resolve as they
    did in the checkout. Reads objects only; writes nothing in `.git`."""
    try:
        out = subprocess.run(
            [
                "git",
                "-c",
                "core.quotePath=false",
                "-C",
                str(checkout),
                "ls-tree",
                "-r",
                "-z",
                base_rev,
            ],
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    patterns: set[str] = set()
    for record in out.split(b"\0"):
        if not record or b"\t" not in record:
            continue
        meta, _, name = record.partition(b"\t")
        mode = meta.split(b" ", 1)[0]
        decoded = os.fsdecode(name)
        if mode == b"120000":
            patterns.add(decoded)
            continue
        if decoded.endswith(".json"):
            patterns.add("*.json")
        for suffix in TS_SUFFIXES:
            if decoded.endswith(suffix):
                patterns.add(f"*{suffix}")
        if decoded == "pnpm-workspace.yaml":
            patterns.add("pnpm-workspace.yaml")
    return sorted(patterns)


def _extract_base_archive(checkout: Path, base_rev: str, temp: Path) -> tuple[bool, str]:
    """`git archive <base>` piped through Python's tar reader into `temp`: reads
    git objects only, never creates worktrees or index files under `.git`."""
    patterns = _base_archive_paths(checkout, base_rev)
    if patterns is None:
        return False, "git ls-tree failed"
    if not patterns:
        return True, ""
    argv = [
        "git",
        "-C",
        str(checkout),
        "archive",
        "--format=tar",
        base_rev,
        "--",
        *patterns,
    ]
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as err:
        return False, str(err)
    try:
        assert proc.stdout is not None
        skipped: list[str] = []

        def base_tar_filter(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
            try:
                return tarfile.data_filter(member, dest)
            except tarfile.FilterError:
                skipped.append(member.name)
                return None

        with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
            archive.extractall(path=temp, filter=base_tar_filter)
        if skipped:
            _log("the BASE archive skipped unsafe link(s): " + ", ".join(sorted(skipped)))
    except (tarfile.TarError, OSError, EOFError, ValueError) as err:
        if proc.stdout is not None:
            proc.stdout.close()
        stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
        proc.wait()
        return False, str(err) if not stderr.strip() else stderr.strip()
    if proc.stdout is not None:
        proc.stdout.close()
    stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
    rc = proc.wait()
    if rc != 0:
        return False, stderr.strip() or f"git archive exited {rc}"
    return True, ""


def build_base_tree(
    checkout: Path,
    base_rev: str,
    typescript: str | None = None,
    extra_configs: list[str] | None = None,
) -> _Tree:
    """Parse the BASE revision of the checkout from a `git archive` extraction,
    so the delta reads the compiler's own BASE file sets without writing `.git`
    (production mounts it read-only). The temp tree is removed before
    returning; a failure is logged and returns a fallback tree so a config
    change fails closed to the full selection."""
    checkout = checkout.resolve()
    temp = tempfile.mkdtemp(prefix="scip-ts-base-")
    try:
        ok, detail = _extract_base_archive(checkout, base_rev, Path(temp))
        if not ok:
            _log(f"the BASE tree could not be built from {base_rev}: {detail}")
            return _Tree(configs={}, fallback="the BASE tree could not be built")
        base_checkout = Path(temp)
        tree = load_tree(base_checkout, typescript, extra_configs)
        tree.rev = base_rev
        if not tree.fallback:
            expanded: set[str] = set()
            members = discover_umbrella_projects(base_checkout, tree=tree, expanded=expanded)
            tree.members = members
            tree.expanded = expanded
        return tree
    finally:
        shutil.rmtree(temp, ignore_errors=True)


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
        "extendedSourceFiles": names("extendedSourceFiles"),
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
            if entry is None or not entry["parsed"]:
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
# path and scope helpers
# ---------------------------------------------------------------------------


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


def _is_generated_member(project: str, checkout: Path | None) -> bool:
    """A directory member the harness indexes through a generated
    `dir/tsconfig.scip.json`: no tracked `tsconfig.json` exists at HEAD.
    The checkout root ('.') is handled like any other explicit directory."""
    if checkout is None:
        return False
    path = posix_path(project).rstrip("/")
    if not path or path.endswith(".json"):
        return False
    directory = checkout if path == "." else checkout / path
    return directory.is_dir() and not (directory / "tsconfig.json").is_file()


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


def _member_stop_config(project: str) -> str:
    """The config `discover` reads and stops at for a member: the explicit
    file a member named by a config is, or the directory member's own
    `tsconfig.json`."""
    path = posix_path(project)
    if path in (".", ""):
        return "tsconfig.json"
    return path if path.endswith(".json") else f"{path.rstrip('/')}/tsconfig.json"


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


def _owner_of(projects: list[str], relpath: str) -> str | None:
    """The member whose scope owns `relpath`, most specific first."""
    owners = [project for project in projects if project_owns(project, relpath)]
    return max(owners, key=scope_specificity) if owners else None


# ---------------------------------------------------------------------------
# one ownership function: parsed fileNames choose the emitting project
# ---------------------------------------------------------------------------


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


def _project_name_to_config(tree: _Tree, checkout: Path | None = None) -> dict[str, str]:
    """Test helper only: production ownership uses `_ownership_pool` (member
    names + reachable `projectReferences` closure). Kept for the guard test
    that a referenced config extended by another is not a shared base."""
    extended = _extended_config_paths(tree)
    out: dict[str, str] = {}
    for path, entry in tree.configs.items():
        if not entry["parsed"] or _is_base_config(tree, path, extended):
            continue
        out.setdefault(_config_project_name(path), path)
    return out


def _canonical_in(base: str, rel: str) -> str | None:
    target = os.path.realpath(os.path.join(base, rel))
    if target == base:
        return "."
    if target.startswith(base + os.sep):
        return posix_path(os.path.relpath(target, base))
    return None


def _canonical_rel(checkout: Path | None, rel: str) -> str | None:
    """The checkout-relative path a symlink or a different spelling resolves
    to, used only as an alias key for ownership; None when it leaves the
    checkout or the checkout is unknown."""
    if checkout is None:
        return None
    return _canonical_in(os.path.realpath(str(checkout)), rel)


def path_aliases(
    tree: _Tree, checkout: Path | None, relpath: str, owners: dict[str, str] | None = None
) -> list[str]:
    """Other parsed spellings of the same physical file (symlinks, directory
    aliases) so a git window path selects and converts the emitted document."""
    if checkout is None:
        return []
    target = _canonical_rel(checkout, relpath)
    if target is None:
        return []
    base = os.path.realpath(str(checkout))
    names: set[str] = set()
    if owners is not None:
        names.update(owners)
    for entry in tree.configs.values():
        if entry["parsed"]:
            names.update(entry["fileNames"])
    out: set[str] = set()
    for name in names:
        if name != posix_path(relpath) and _canonical_in(base, name) == target:
            out.add(name)
    return sorted(out)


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
    errored: set[str] = set()
    for name, config in names.items():
        entry = tree.entry(config)
        if entry is None or not entry["parsed"]:
            continue
        if entry["errors"]:
            errored.add(name)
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
        order: list[str] = []
        for _rel, name in entries:
            if name not in order:
                order.append(name)
        # scip-typescript refuses a config with any non-18003 diagnostic and
        # indexes nothing; a clean co-emitter must own the file, and an errored
        # config keeps ownership only when no clean holder exists.
        clean = [name for name in order if name not in errored]
        pool = clean or order
        in_scope = [name for name in pool if project_owns(name, key)]
        pool = in_scope or pool
        chosen = min(pool, key=lambda name: (-scope_specificity(name), posix_path(name)))
        for rel, _name in entries:
            owners[rel] = chosen
        owners.setdefault(key, chosen)
    tree._ownership_cache[cache_key] = owners
    return owners


def ownership_of(
    tree: _Tree, checkout: Path | None = None, extra_projects: list[str] | tuple[str, ...] = ()
) -> dict[str, str] | None:
    """`owner(file)`: the emitting project chosen deterministically among the
    candidate projects whose parsed fileNames hold the file, preferring an
    error-free holder (a config with a non-TS18003 diagnostic indexes nothing),
    then the most specific in-scope member. Candidates are exactly the member
    set plus its transitive projectReferences closure (`_ownership_pool`). Files that
    resolve to one physical path through symlinks form one ownership group; the
    chosen owner is recorded under every spelling and the canonical path. None
    when the oracle did not read the tree."""
    if tree.fallback:
        return None
    return _owners_for_pool(tree, checkout, _ownership_pool(tree, checkout, extra_projects))


def _membership(
    tree: _Tree, projects: list[str], checkout: Path | None = None
) -> dict[str, list[str]] | None:
    """Each member's owned file set (its residual when another member owns part
    of its parsed files), or None when the oracle could not read the tree."""
    if tree.fallback:
        return None
    owners = ownership_of(tree, checkout, projects) or {}
    out: dict[str, list[str]] = {}
    for project in projects:
        ident = project_identity(project, checkout)
        entry = tree.entry(_member_config(project, checkout))
        if entry is None or not entry["parsed"]:
            out[project] = []
            continue
        seen: set[str] = set()
        owned: list[str] = []
        for name in entry["fileNames"]:
            if name in seen:
                continue
            seen.add(name)
            if owners.get(name) == ident:
                owned.append(name)
        out[project] = owned
    return out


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
    parsed fileNames hold that owner(file) assigns to it. None when the oracle
    cannot tell, when the member has no child members (and is not the checkout
    root), or when nothing is left for a non-root member."""
    if tree.fallback:
        return None
    entry = tree.entry(_checkout_rel(checkout, _indexer_config(checkout, member)))
    if entry is None or not entry["parsed"] or not entry["fileNames"]:
        return None
    scope = project_scope(member)
    others = [other for other in known if other != member and _scope_beneath(scope, other)]
    if not others and not _is_root_member(member):
        return None
    owners = ownership_of(tree, checkout, known) or {}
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
    if not entry["parsed"]:
        return True
    return relpath in set(entry["fileNames"]) and not project_owns(member, relpath)


# ---------------------------------------------------------------------------
# the conservative tree reader (used only when the oracle cannot run)
# ---------------------------------------------------------------------------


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
                "extendedSourceFiles": [],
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
            "extendedSourceFiles": [],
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


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------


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
    if tree.fallback:
        return None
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
                owners = ownership_of(disc.tree, disc.checkout, [project, *covered]) or {}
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
        disc.add(project)


def discover_umbrella_projects(
    checkout: Path,
    tsconfig: Path | None = None,
    expanded: set[str] | None = None,
    tree: _Tree | None = None,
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
    if tree is None:
        tree = load_tree(checkout)
    if tree.fallback:
        if not tree.configs:
            tree.configs = _fallback_entries(checkout, _fallback_config_paths(checkout))
        return _fallback_discover(checkout, root, tree, expanded)
    try:
        root_rel = posix_path(str(root.resolve().relative_to(checkout)))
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
    if entry is None or not entry["parsed"] or not _is_solution_entry(entry):
        return []
    disc = _Discovery(checkout, tree)
    _expand_references(disc, root_rel, set())
    for directory in _workspace_package_dirs(checkout):
        disc.add(directory, scope_dedupe=True)
    if expanded is not None:
        expanded.update(disc.expanded)
    return disc.members


def expanded_config_paths(checkout: Path, tree: _Tree | None = None) -> set[str]:
    checkout = checkout.resolve()
    expanded: set[str] = set()
    discover_umbrella_projects(checkout, expanded=expanded, tree=tree)
    return expanded


def _config_like_paths(
    tree: _Tree | None,
    projects: list[str],
    checkout: Path | None,
    expanded: set[str] | None,
    base_tree: _Tree | None = None,
) -> set[str]:
    """Paths whose change can alter a project's config reading: member stop
    configs, configs discovered/expanded through, every parsed tree config and
    every config another config extends."""
    out: set[str] = set(expanded or ())
    for project in projects:
        out.add(_member_config(project, checkout))
        out.add(_member_stop_config(project))
    for tree_item in (tree, base_tree):
        if tree_item is None or tree_item.fallback:
            continue
        for path, entry in tree_item.configs.items():
            out.add(posix_path(path))
            out.update(posix_path(base) for base in entry["extendedSourceFiles"])
    return out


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


def _extended_closure(tree: _Tree, config: str) -> set[str]:
    entry = tree.entry(config)
    if entry is None or not entry["parsed"]:
        return set()
    out: set[str] = set()
    stack = list(entry["extendedSourceFiles"])
    while stack:
        path = posix_path(stack.pop())
        if path in out:
            continue
        out.add(path)
        base = tree.entry(path)
        if base is not None and base["parsed"]:
            stack.extend(base["extendedSourceFiles"])
    return out


def _projects_touching_config(
    tree: _Tree | None, projects: list[str], path: str, checkout: Path | None
) -> list[str]:
    if tree is None or tree.fallback:
        return []
    wanted = posix_path(path)
    out: list[str] = []
    for project in projects:
        closures = _closure_configs(tree, project, checkout)
        if wanted in closures:
            out.append(project)
            continue
        if any(wanted in _extended_closure(tree, config) for config in closures):
            out.append(project)
    return out


def _select_owner_members(
    tree: _Tree | None,
    owner: str,
    projects: list[str],
    checkout: Path | None,
) -> list[str]:
    """The member targets whose run covers the project identity `owner`: the
    member itself, or every member whose reference closure reaches it."""
    if tree is None or tree.fallback:
        return []
    identities = {project_identity(project, checkout): project for project in projects}
    if owner in identities:
        return [identities[owner]]
    target_config = None
    for path in tree.configs:
        if _config_project_name(path) == owner:
            target_config = path
            break
    if target_config is None:
        target_config = _member_config(owner, checkout)
    return [
        project
        for project in projects
        if target_config in _closure_configs(tree, project, checkout)
    ]


def _scope_owners(projects: list[str], path: str) -> list[str]:
    owners = [project for project in projects if project_owns(project, path)]
    if not owners:
        return []
    best = max(scope_specificity(project) for project in owners)
    return [project for project in owners if scope_specificity(project) == best]


def _nearest_package_manifest(
    scope: str, checkout: Path | None, exists: Callable[[str], bool] | None = None
) -> str | None:
    """The nearest package manifest enclosing `scope`. `exists` defaults to the
    HEAD checkout's filesystem; a BASE-revision walk passes a `git show` reader."""
    if checkout is None and exists is None:
        return None
    if exists is None:
        assert checkout is not None

        def exists(rel: str) -> bool:
            return (checkout / rel).is_file()

    current = "" if scope in ("", ".") else posix_path(scope).rstrip("/")
    while True:
        candidate = f"{current}/package.json" if current else "package.json"
        if exists(candidate):
            return candidate
        if not current:
            return None
        parent = str(PurePosixPath(current).parent)
        current = "" if parent == "." else posix_path(parent)


_MANIFEST_RESOLUTION_FIELDS = (
    "imports",
    "exports",
    "type",
    "main",
    "module",
    "browser",
    "types",
    "typings",
    "bin",
)


def _base_canonical_rel(checkout: Path | None, rev: str, rel: str) -> str | None:
    """The checkout-relative path a BASE spelling resolves to, following the
    symlinks the BASE tree itself tracks (the HEAD filesystem may have lost
    the link the window changed). Reads git objects only; None when a path
    component is not in the BASE tree."""
    if checkout is None:
        return None
    current = ""
    for part in posix_path(rel).split("/"):
        current = f"{current}/{part}" if current else part
        listed = subprocess.run(
            ["git", "-C", str(checkout), "ls-tree", "-z", rev, "--", current],
            capture_output=True,
            check=False,
        )
        if listed.returncode != 0:
            return None
        wanted = os.fsencode(current)
        mode = kind = b""
        seen = False
        for record in listed.stdout.split(b"\0"):
            if not record or b"\t" not in record:
                continue
            meta, _, name = record.partition(b"\t")
            if name != wanted:
                seen = True  # a listing beneath it: a directory
                continue
            fields = meta.split(b" ")
            mode, kind = fields[0], fields[1]
            break
        if kind == b"blob" and mode == b"120000":
            link = subprocess.run(
                ["git", "-C", str(checkout), "show", f"{rev}:{current}"],
                capture_output=True,
                check=False,
            )
            if link.returncode != 0:
                return None
            target = posix_path(os.fsdecode(link.stdout).strip())
            parent = str(PurePosixPath(current).parent)
            current = (
                posix_path(os.path.normpath(f"{parent}/{target}" if parent != "." else target))
                if target and not target.startswith("/")
                else None
            )
            if current is None or current.startswith("../") or current == "/":
                return None
        elif kind == b"blob":
            return current  # a regular file ends the walk
        elif kind != b"tree" and not seen:
            return None  # nothing at this component in the BASE tree
    return current


def _base_revision_reader(checkout: Path, rev: str) -> Callable[[str], bytes | None]:
    """A BASE revision's file reader: `git show <rev>:<path>` reads objects
    without touching the HEAD checkout's files or writing in `.git`."""

    def read(rel: str) -> bytes | None:
        proc = subprocess.run(
            ["git", "-C", str(checkout), "show", f"{rev}:{rel}"],
            capture_output=True,
            check=False,
        )
        return proc.stdout if proc.returncode == 0 else None

    return read


def _manifest_has_resolution_fields(read: Callable[[str], bytes | None], manifest: str) -> bool:
    """Whether this package.json carries fields Node/TypeScript resolve
    through (imports, exports, type, entry points). A metadata-only edit does
    not change what a nested member resolves from it. A manifest the revision
    does not carry reads as if it did."""
    raw = read(manifest)
    if raw is None:
        return True
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return True
    return isinstance(data, dict) and any(field in data for field in _MANIFEST_RESOLUTION_FIELDS)


def _enclosing_manifest_members(
    projects: list[str],
    checkout: Path | None,
    path: str,
    read: Callable[[str], bytes | None] | None = None,
) -> list[str]:
    """Members that resolve this package.json as their nearest enclosing
    package manifest: directory at or under the manifest's directory and no
    closer package.json. A member nested under another member's directory is
    only pulled when the manifest carries resolution fields the nested member
    can consume. `read` defaults to the HEAD checkout's files; a BASE-revision
    reader walks the tree as it stood at BASE, so a deleted (or newly added)
    manifest still selects the members whose nearest manifest it was there."""
    if checkout is None:
        return []
    manifest = posix_path(path)
    if PurePosixPath(manifest).name != "package.json":
        return []
    if read is None:

        def read(rel: str) -> bytes | None:
            file = checkout / rel
            return file.read_bytes() if file.is_file() else None

    def exists(rel: str) -> bool:
        return read(rel) is not None

    manifest_dir = str(PurePosixPath(manifest).parent)
    manifest_dir = "." if manifest_dir in ("", ".") else posix_path(manifest_dir)
    if manifest_dir == ".":
        return list(projects)
    resolution_fields = _manifest_has_resolution_fields(read, manifest)
    scopes = [(project, project_scope(project)) for project in projects]
    out: list[str] = []
    for project, scope in scopes:
        if scope in ("", ".") or not project_owns(manifest_dir, scope):
            continue
        if not resolution_fields and any(
            other != project
            and other_scope not in ("", ".")
            and other_scope != scope
            and project_owns(other_scope, scope)
            for other, other_scope in scopes
        ):
            continue
        if _nearest_package_manifest(scope, None, exists) == manifest:
            out.append(project)
    return out


def _compiled_manifest_members(
    tree: _Tree,
    projects: list[str],
    checkout: Path | None,
    path: str,
    read: Callable[[str], bytes | None] | None = None,
) -> list[str]:
    """Members that compile a source whose nearest package manifest is this
    package.json — the walk a member's own directory never sees: NodeNext
    resolves a source's `#imports` through the nearest manifest of the
    *source*, which may sit outside the member's directory (a root config
    including `../pkg/sub/*.ts`). `read` defaults to the HEAD checkout's
    files; a BASE-revision reader walks the tree as it stood at BASE. A
    metadata-only manifest resolves nothing a source consumes, as in
    `_enclosing_manifest_members`."""
    if checkout is None or tree.fallback:
        return []
    manifest = posix_path(path)
    if PurePosixPath(manifest).name != "package.json":
        return []
    if read is None:

        def read(rel: str) -> bytes | None:
            file = checkout / rel
            return file.read_bytes() if file.is_file() else None

    if not _manifest_has_resolution_fields(read, manifest):
        return []

    def exists(rel: str) -> bool:
        return read(rel) is not None

    out: list[str] = []
    for project in projects:
        for config in _closure_configs(tree, project, checkout):
            entry = tree.entry(config)
            if entry is None or not entry["parsed"]:
                continue
            for name in entry["fileNames"]:
                if not is_typescript_path(name):
                    continue
                if _nearest_package_manifest(str(PurePosixPath(name).parent), None, exists) == (
                    manifest
                ):
                    if project not in out:
                        out.append(project)
                    break
            if project in out:
                break
    return out


def _competing_member_targets(
    tree: _Tree,
    checkout: Path | None,
    projects: list[str],
    members: list[str],
    owners: dict[str, str],
) -> list[str]:
    """The member targets that own any document the touched members (or the
    projects in their reference closure) emit: a manifest change rebuilds its
    touched member, and a full pass keeps the owner's copy of every shared
    document."""
    out: list[str] = []
    for member in members:
        member_config = _member_config(member, checkout)
        residual = (
            _residual_files(tree, checkout, projects, member) if checkout is not None else None
        )
        for config in _closure_configs(tree, member, checkout):
            entry = tree.entry(config)
            if entry is None or not entry["parsed"]:
                continue
            names = (
                list(residual)
                if config == member_config and residual is not None
                else entry["fileNames"]
            )
            for name in names:
                owner = owners.get(name)
                if owner is None:
                    continue
                for project in _select_owner_members(tree, owner, projects, checkout):
                    if project not in out:
                        out.append(project)
    return out


# ---------------------------------------------------------------------------
# the delta filter
# ---------------------------------------------------------------------------


def _read_lines(path: Path | None) -> list[str]:
    if path is None or not path.is_file():
        return []
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from utf8_paths import utf8_names

    return list(utf8_names(name for name in path.read_bytes().split(b"\0") if name))


def _reachable_files(
    tree: _Tree, checkout: Path | None, members: list[str] | None
) -> set[str] | None:
    if tree.fallback or members is None:
        return None
    configs: set[str] = set()
    for member in members:
        configs |= _closure_configs(tree, member, checkout)
    files: set[str] = set()
    for config in configs:
        entry = tree.entry(config)
        if entry is not None and entry["parsed"]:
            files.update(entry["fileNames"])
    return files


def _base_reach_members(
    base_tree: _Tree, projects: list[str] | None, explicit: bool = False
) -> list[str] | None:
    """BASE reachability uses the discovered BASE members, or the caller's
    explicit project set when BASE discovery found no umbrella root. With
    `explicit` the caller named every side itself: the same list drives BASE
    even when BASE discovery found other members (a root config that
    references only some of them)."""
    if explicit and projects:
        return projects
    if base_tree.members:
        return base_tree.members
    return projects


def _dropped_project_files(
    base_tree: _Tree,
    head_tree: _Tree,
    checkout: Path | None,
    head_members: list[str] | None = None,
    explicit: bool = False,
) -> list[str]:
    """Files a project's closure parsed at BASE that no HEAD member's closure
    parses: a removed config, a removed projectReference, or a shrink."""
    if base_tree.fallback:
        return []
    base_reachable = _reachable_files(
        base_tree, checkout, _base_reach_members(base_tree, head_members, explicit)
    )
    head_reachable = _reachable_files(head_tree, checkout, head_members)
    dropped: set[str] = set()
    if base_reachable is not None and head_reachable is not None:
        dropped.update(base_reachable - head_reachable)
    base_extended = _extended_config_paths(base_tree)
    for path, base_entry in base_tree.configs.items():
        if not base_entry["parsed"] or _is_base_config(base_tree, path, base_extended):
            continue
        head_entry = None if head_tree.fallback else head_tree.entry(path)
        head_files = (
            set(head_entry["fileNames"])
            if head_entry is not None and head_entry["parsed"]
            else set()
        )
        dropped.update(set(base_entry["fileNames"]) - head_files)
    return sorted(dropped)


def select_projects_for_delta(
    projects: list[str],
    changed_paths: list[str],
    base_configs: dict[str, dict[str, Any]] | None = None,
    expanded: set[str] | None = None,
    membership: dict[str, list[str]] | None = None,
    tree: _Tree | None = None,
    checkout: Path | None = None,
    base_tree: _Tree | None = None,
    dropped_files: list[str] | None = None,
    aliased_changed: list[str] | None = None,
    deleted_paths: list[str] | None = None,
    explicit_projects: bool = False,
) -> list[str]:
    if not projects:
        return []
    paths = [posix_path(path) for path in changed_paths]
    deleted_set = {posix_path(path) for path in (deleted_paths or [])}
    if any(is_shared_change(path) for path in paths):
        return list(projects)
    if tree is None:
        tree = (
            load_tree(checkout) if checkout is not None else _Tree(configs={}, fallback="no tree")
        )
    if tree.fallback:
        return _select_fallback(projects, paths, base_configs, expanded, membership, tree, checkout)
    head_owners = ownership_of(tree, checkout, projects) or {}
    base_owners: dict[str, str] = {}
    if base_tree is not None and not base_tree.fallback:
        base_owners = ownership_of(base_tree, checkout, projects) or {}
    config_paths = _config_like_paths(tree, projects, checkout, expanded, base_tree)
    generated_members = [p for p in projects if _is_generated_member(p, checkout)]
    selected: list[str] = []
    dropped_deleted: list[str] = []
    saw_config = False

    def add(project: str) -> None:
        if project in projects and project not in selected:
            selected.append(project)

    if (
        not explicit_projects
        and base_tree is not None
        and not base_tree.fallback
        and base_tree.members is not None
        and {project_identity(p, checkout) for p in _base_reach_members(base_tree, projects) or []}
        != {project_identity(p, checkout) for p in projects}
    ):
        # discovery's member set moved between BASE and HEAD: only the full
        # set retires the departing member's rows and covers the entering one
        member_set_moved = True
    else:
        member_set_moved = False

    for path in paths:
        if base_tree is None or base_tree.fallback:
            _log(f"the BASE tree is unavailable — keeping the full project set for {path}")
            return list(projects)
        is_deleted = path in deleted_set or (
            checkout is not None and not os.path.lexists(os.path.join(str(checkout), path))
        )
        if is_deleted and checkout is not None and base_tree is not None and not base_tree.fallback:
            target_canon = _canonical_rel(checkout, path)
            prefix = path.rstrip("/") + "/"
            base_reach = (
                _reachable_files(
                    base_tree, checkout, _base_reach_members(base_tree, projects, explicit_projects)
                )
                or set()
            )
            head_reach = _reachable_files(tree, checkout, projects) or set()
            for spelling in sorted(base_reach):
                if spelling in head_reach and os.path.exists(os.path.join(str(checkout), spelling)):
                    continue
                if not is_typescript_path(spelling):
                    continue
                matches = (
                    spelling == path
                    or spelling.startswith(prefix)
                    or (
                        target_canon is not None
                        and _canonical_rel(checkout, spelling) == target_canon
                    )
                )
                if matches and spelling not in dropped_deleted:
                    dropped_deleted.append(spelling)
        if path in config_paths:
            saw_config = True
            if member_set_moved:
                return list(projects)
            base_expanded = (
                base_tree.expanded
                if base_tree is not None and base_tree.expanded is not None
                else set()
            )
            if (expanded is not None and path in expanded) or path in base_expanded:
                return list(projects)
            narrow = _projects_touching_config(tree, projects, path, checkout)
            for project in _projects_touching_config(base_tree, projects, path, checkout):
                if project not in narrow:
                    narrow.append(project)
            if not narrow:
                entry = tree.entry(path)
                if entry is None or not entry["parsed"]:
                    return list(projects)
            if base_tree is not None and not base_tree.fallback:
                for dropped in _dropped_project_files(
                    base_tree, tree, checkout, projects, explicit_projects
                ):
                    owner = head_owners.get(dropped)
                    covered = (
                        _select_owner_members(tree, owner, projects, checkout) if owner else []
                    )
                    if covered:
                        for project in covered:
                            if project not in narrow:
                                narrow.append(project)
                    elif is_typescript_path(dropped) and dropped not in dropped_deleted:
                        dropped_deleted.append(dropped)
                base_reach = (
                    _reachable_files(
                        base_tree,
                        checkout,
                        _base_reach_members(base_tree, projects, explicit_projects),
                    )
                    or set()
                )
                head_reach = _reachable_files(tree, checkout, projects) or set()
                for changed_file in sorted(base_reach | head_reach):
                    if base_owners.get(changed_file) == head_owners.get(changed_file):
                        continue
                    head_owner = head_owners.get(changed_file)
                    if head_owner is not None:
                        for project in _select_owner_members(tree, head_owner, projects, checkout):
                            if project not in narrow:
                                narrow.append(project)
                    elif is_typescript_path(changed_file):
                        if changed_file not in dropped_deleted:
                            dropped_deleted.append(changed_file)
            for project in narrow:
                add(project)
            continue
        if not is_index_trigger(path):
            continue
        if is_typescript_path(path):
            if aliased_changed is not None:
                for alias in path_aliases(tree, checkout, path, head_owners):
                    if alias not in aliased_changed:
                        aliased_changed.append(alias)
            head_owner = head_owners.get(path)
            if head_owner is not None:
                for project in _select_owner_members(tree, head_owner, projects, checkout):
                    add(project)
            base_owner = base_owners.get(path) if base_owners else None
            if base_owner is None and base_owners and base_tree is not None:
                # the document may live under a symlinked spelling at BASE:
                # that alias's owner is the member whose rows this path moves
                for alias in path_aliases(base_tree, checkout, path, base_owners):
                    base_owner = base_owners.get(alias)
                    if base_owner is not None:
                        break
            if base_owner is not None:
                for project in _select_owner_members(base_tree, base_owner, projects, checkout):
                    add(project)
            if head_owner is None and base_owner is None:
                for project in generated_members:
                    if project_owns(project, path):
                        add(project)
            if is_project_config_change(path):
                saw_config = True
            continue
        if is_project_config_change(path):
            saw_config = True
            touched = _scope_owners(projects, path)
            if PurePosixPath(path).name == "package.json":
                for project in _enclosing_manifest_members(projects, checkout, path):
                    if project not in touched:
                        touched.append(project)
                # a deleted or newly-added manifest is nobody's nearest one on
                # the HEAD tree: also take the members whose nearest enclosing
                # manifest at BASE was this path
                if base_tree is not None and base_tree.rev:
                    base_read = _base_revision_reader(checkout, base_tree.rev)
                    for project in _enclosing_manifest_members(projects, checkout, path, base_read):
                        if project not in touched:
                            touched.append(project)
                # a compiled source's nearest manifest may sit outside every
                # member's directory: check it on both revisions, so a
                # resolution change reindexes the member that compiles it
                for project in _compiled_manifest_members(tree, projects, checkout, path):
                    if project not in touched:
                        touched.append(project)
                if base_tree is not None and base_tree.rev:
                    base_read = _base_revision_reader(checkout, base_tree.rev)
                    for project in _compiled_manifest_members(
                        base_tree, projects, checkout, path, base_read
                    ):
                        if project not in touched:
                            touched.append(project)
            for project in touched:
                add(project)
            for project in _competing_member_targets(
                tree, checkout, projects, touched, head_owners
            ):
                add(project)
    if (
        checkout is not None
        and base_tree is not None
        and not base_tree.fallback
        and not tree.fallback
    ):
        # A changed or deleted directory link retires its emitted spelling
        # while the same physical file survives under another one: compare
        # the emitted spellings on both sides, select the new owner, and
        # carry the surviving spelling to the convert window, so the wrapper
        # runs the indexer on the combined changed list.
        link_base_reach = (
            _reachable_files(
                base_tree, checkout, _base_reach_members(base_tree, projects, explicit_projects)
            )
            or set()
        )
        link_head_reach = _reachable_files(tree, checkout, projects) or set()
        head_canons: dict[str, str] = {}
        for spelling in sorted(link_base_reach | link_head_reach):
            if not is_typescript_path(spelling):
                continue
            if base_owners.get(spelling) == head_owners.get(spelling):
                continue
            head_owner = head_owners.get(spelling)
            if os.path.lexists(os.path.join(str(checkout), spelling)):
                if head_owner is None or spelling not in link_head_reach:
                    continue
                if aliased_changed is not None and spelling not in aliased_changed:
                    aliased_changed.append(spelling)
                for project in _select_owner_members(tree, head_owner, projects, checkout):
                    if project not in selected:
                        selected.append(project)
                continue
            if spelling not in dropped_deleted:
                dropped_deleted.append(spelling)
            # the same physical file may survive under another spelling; at
            # BASE it resolved through the link the window changed, so its
            # canonical path is read from the BASE tree's own objects
            base_canon = (
                _base_canonical_rel(checkout, base_tree.rev, spelling) if base_tree.rev else None
            )
            if base_canon is None:
                continue
            if not head_canons:
                for other in link_head_reach:
                    canon = _canonical_rel(checkout, other)
                    if canon is not None:
                        head_canons.setdefault(canon, other)
            survivor = head_canons.get(base_canon)
            survivor_owner = head_owners.get(survivor) if survivor else None
            if survivor is None or survivor_owner is None:
                continue
            if aliased_changed is not None and survivor not in aliased_changed:
                aliased_changed.append(survivor)
            for project in _select_owner_members(tree, survivor_owner, projects, checkout):
                if project not in selected:
                    selected.append(project)
    unowned_ts = [
        path
        for path in paths
        if is_typescript_path(path)
        and path not in head_owners
        and path not in base_owners
        and not any(project_owns(project, path) for project in generated_members)
    ]
    if dropped_files is not None:
        for path in sorted(set(dropped_deleted)):
            if is_typescript_path(path) and path not in dropped_files:
                dropped_files.append(path)
    if unowned_ts and (selected or saw_config):
        return list(projects)
    return [project for project in projects if project in selected]


def _dropped_reference(path: str, base: dict[str, Any], entry: dict[str, Any] | None) -> bool:
    base_refs = {
        _resolve_reference(path, posix_path(str(ref["path"])))
        for ref in base.get("references") or []
        if isinstance(ref, dict) and isinstance(ref.get("path"), str)
    }
    if not base_refs:
        return False
    head_refs = set(entry["projectReferences"]) if entry is not None and entry["parsed"] else set()
    return not base_refs.issubset(head_refs)


def _fallback_base_config(checkout: Path, base_rev: str, relpath: str) -> dict[str, Any] | None:
    """A changed config's raw object at BASE, read only when the oracle could
    not run: the conservative fallback's view of an umbrella or a shrink."""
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


def _raw_field_set(data: dict[str, Any], key: str) -> tuple[bool, set[str] | None]:
    value = data.get(key)
    if value is None:
        return True, None
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return True, set(value)
    return False, None


def _raw_only_grows(base: dict[str, Any], head: dict[str, Any]) -> bool:
    """Conservative fallback for a changed config with no oracle: True only
    when every raw membership field can only add files over BASE. A field the
    base leaves unset while HEAD makes it explicit can shrink the compiler's
    default include, so it is never treated as growth."""
    if base.get("extends") != head.get("extends"):
        return False
    if base.get("compilerOptions") != head.get("compilerOptions"):
        return False
    for key in ("files", "include", "exclude"):
        ok_base, base_set = _raw_field_set(base, key)
        ok_head, head_set = _raw_field_set(head, key)
        if not ok_base or not ok_head:
            return False
        if key in ("files", "include"):
            if base_set is None:
                if head_set is not None:
                    return False
            elif head_set is None or not base_set <= head_set:
                return False
        else:
            if base_set is None:
                if head_set is not None:
                    return False
            elif head_set is not None and not head_set <= base_set:
                return False
    return True


def _select_fallback(
    projects: list[str],
    paths: list[str],
    base_configs: dict[str, dict[str, Any]] | None,
    expanded: set[str] | None,
    membership: dict[str, list[str]] | None,
    tree: _Tree,
    checkout: Path | None,
) -> list[str]:
    """No-oracle selection: directory-prefix scope stays the fallback shape."""
    selected: list[str] = []
    stop_configs = {_member_stop_config(project): project for project in projects}
    for path in paths:
        name = PurePosixPath(path).name
        walked = (
            (name.startswith("tsconfig") and name.endswith(".json"))
            or path in stop_configs
            or (expanded is not None and path in expanded)
            or (base_configs is not None and path in base_configs)
        )
        if walked:
            stop = stop_configs.get(path)
            if stop is not None:
                base = (base_configs or {}).get(path)
                if base is not None and is_umbrella_tsconfig(base):
                    return list(projects)
                if base is not None and _dropped_reference(
                    path, base, tree.entry(path) if not tree.fallback else None
                ):
                    return list(projects)
                if base is not None and checkout is not None:
                    try:
                        head_data = load_tsconfig(checkout / path)
                    except (OSError, ValueError):
                        head_data = None
                    if head_data is None or not _raw_only_grows(base, head_data):
                        return list(projects)
                if "/" in path:
                    directory = _config_dir(path)
                    if any(
                        (scope := project_scope(project)) not in ("", ".")
                        and project != stop
                        and _under(scope, directory)
                        for project in projects
                    ):
                        return list(projects)
                candidate = [stop]
                for referrer in _referrers(tree, projects, path, checkout):
                    if referrer not in candidate:
                        candidate.append(referrer)
                for project in candidate:
                    if project in projects and project not in selected:
                        selected.append(project)
                continue
            if expanded is not None and path in expanded:
                return list(projects)
            if base_configs is not None and is_umbrella_tsconfig(base_configs.get(path, {})):
                return list(projects)
            if tree.fallback:
                return list(projects)
            owner = _owner_of(projects, path)
            entry = tree.entry(path)
            if entry is None or not entry["parsed"]:
                return [owner] if owner is not None else list(projects)
            if entry["projectReferences"]:
                return list(projects)
            candidate = [owner] if owner else []
            for referrer in _referrers(tree, projects, path, checkout):
                if referrer not in candidate:
                    candidate.append(referrer)
            for project in candidate:
                if project in projects and project not in selected:
                    selected.append(project)
            continue
        if not is_index_trigger(path):
            continue
        holders = [project for project in projects if project_owns(project, path)]
        for project in holders:
            if project not in selected:
                selected.append(project)
    unowned_ts = [
        path
        for path in paths
        if is_typescript_path(path) and not any(project_owns(p, path) for p in projects)
    ]
    if unowned_ts and (
        selected or any(is_member_config_change(path, projects, expanded) for path in paths)
    ):
        return list(projects)
    return [project for project in projects if project in selected]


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
    string once per process. The oracle's parsed references drive the walk;
    without it the raw JSON does, the one field `extends` never rewrites."""
    if root in seen:
        return
    seen.add(root)
    config = _indexer_config(checkout, root)
    rel = _checkout_rel(checkout, config)
    entry = tree.entry(rel)
    if entry is not None and not entry["parsed"]:
        yield root, False
        return
    if entry is not None:
        references = [_reference_project(rel, ref) for ref in entry["projectReferences"]]
        has_files = entry["declaresFiles"]
        has_references = bool(entry["projectReferences"])
    else:
        if not config.is_file():
            return
        try:
            data: dict[str, Any] = load_tsconfig(config)
        except (OSError, ValueError):
            yield root, False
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
        yield from _walk_references(checkout, tree, os.path.join(str(checkout), reference), seen)
    if has_files or not references:
        yield root, has_references


_GLOB_CHARS = re.compile(r"[*?]")


def _raw_files_stay_in(config: Path) -> bool:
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
        if "${configdir}" in entry.lower():
            if not entry.lower().startswith("${configdir}"):
                return False
            entry = str(config.parent) + "/" + entry[len("${configDir}") :].lstrip("/\\")
        fixed = _GLOB_CHARS.split(entry, maxsplit=1)[0]
        path = os.path.normpath(os.path.join(config.parent, fixed))
        if path != directory and not path.startswith(directory + os.sep):
            return False
    return True


def _files_stay_in(tree: _Tree, checkout: Path, config: Path) -> bool:
    if tree.fallback:
        return _raw_files_stay_in(config)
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


# ---------------------------------------------------------------------------
# the CLI the shell caller drives
# ---------------------------------------------------------------------------


def _write_projects(projects: list[str]) -> None:
    for project in projects:
        sys.stdout.buffer.write(os.fsencode(project) + b"\0")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    discover = sub.add_parser("discover", help="print umbrella member directories")
    discover.add_argument("checkout", type=Path)
    discover.add_argument("--tree", type=Path, help="persisted oracle tree to read or write")

    filt = sub.add_parser("filter", help="narrow projects to the delta's changed paths")
    filt.add_argument("--changed-file-list", type=Path)
    filt.add_argument("--deleted-file-list", type=Path)
    filt.add_argument("--base-rev", help="read the BASE tree from this rev's git archive")
    filt.add_argument("--base-tree", type=Path, help="persisted BASE oracle tree")
    filt.add_argument("--tree", type=Path, help="persisted HEAD oracle tree")
    filt.add_argument("--dropped-file-list", type=Path, help="deleted paths the shrink dropped")
    filt.add_argument(
        "--extra-changed-list",
        type=Path,
        help="emitted spellings of changed files through symlinks or aliases",
    )
    filt.add_argument("--checkout", type=Path, help="checkout to parse and read BASE configs from")
    filt.add_argument(
        "--explicit-projects",
        action="store_true",
        help="the caller named the member set itself; use it on both sides even "
        "when BASE discovery finds other members",
    )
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
    plan.add_argument("--tree", type=Path, help="persisted oracle tree")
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
    config.add_argument("--checkout", type=Path)
    config.add_argument("--tree", type=Path)
    config.add_argument("--base-tree", type=Path)
    config.add_argument(
        "--explicit-projects",
        action="store_true",
        help="accepted for the same call shape as `filter`; the projects are explicit here",
    )
    config.add_argument("projects", nargs="*")

    args = parser.parse_args(argv)

    def explicit_configs(names: list[str]) -> list[str]:
        # A member named by a config file is a config the tree scan may never
        # see: seed both oracle trees with it so its owner map names it.
        return [posix_path(name) for name in names if posix_path(name).endswith(".json")]

    if args.cmd == "discover":
        tree = load_or_build_tree(args.checkout, args.tree)
        expanded: set[str] = set()
        projects = discover_umbrella_projects(args.checkout, tree=tree, expanded=expanded)
        tree.members = projects
        tree.expanded = expanded
        if args.tree is not None:
            save_tree(tree, args.tree)
    elif args.cmd == "plan":
        extra = explicit_configs(list(args.targets) + list(args.known_project))
        tree = (
            load_or_build_tree(args.checkout, args.tree, extra_configs=extra)
            if args.tree is not None
            else load_tree(args.checkout, extra_configs=extra)
        )
        for record in write_plan(
            args.checkout, list(args.targets), args.known_project or None, tree
        ):
            for field in record:
                sys.stdout.buffer.write(os.fsencode(field) + b"\0")
        return 0
    elif args.cmd == "has-shared":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        return 0 if any(is_shared_change(path) for path in changed) else 1
    elif args.cmd == "has-config":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        projects = [posix_path(project) for project in args.projects]
        extra = explicit_configs(projects)
        tree = None
        base_tree = None
        expanded = None
        if args.checkout is not None:
            tree = load_or_build_tree(args.checkout, args.tree, extra_configs=extra)
            expanded = expanded_config_paths(args.checkout, tree=tree)
            if args.base_tree is not None:
                base_tree = read_tree_file(args.base_tree)
        config_paths = _config_like_paths(tree, projects, args.checkout, expanded, base_tree)
        return (
            0
            if any(
                posix_path(path) in config_paths
                or is_member_config_change(path, projects, expanded)
                for path in changed
            )
            else 1
        )
    else:
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        deleted_paths = [posix_path(path) for path in _read_lines(args.deleted_file_list)]
        changed = [posix_path(path) for path in changed]
        # `./` and `.` name the same member: one spelling reaches ownership,
        # generated membership and the project scope.
        projects = [posix_path(project) for project in args.projects]
        extra = explicit_configs(projects)
        if args.checkout is not None:
            tree = load_or_build_tree(args.checkout, args.tree, extra_configs=extra)
            expanded = expanded_config_paths(args.checkout, tree=tree)
        else:
            tree = _Tree(configs={}, fallback="no tree")
            expanded = None
        base_tree = None
        base_configs: dict[str, dict[str, Any]] | None = None
        if args.base_rev and args.checkout is not None:
            base_tree = read_tree_file(args.base_tree) if args.base_tree is not None else None
            if base_tree is None:
                base_tree = build_base_tree(args.checkout, args.base_rev, None, extra)
                if args.base_tree is not None:
                    save_tree(base_tree, args.base_tree)
            if tree.fallback and base_tree.fallback:
                base_configs = {}
                stop_configs = {_member_stop_config(project) for project in projects}
                for path in changed:
                    name = PurePosixPath(path).name
                    if (name.startswith("tsconfig") and name.endswith(".json")) or (
                        path in stop_configs
                    ):
                        parsed = _fallback_base_config(args.checkout, args.base_rev, path)
                        if parsed is not None:
                            base_configs[path] = parsed
        aliases: list[str] = []
        dropped: list[str] = []
        projects = select_projects_for_delta(
            projects,
            changed,
            base_configs,
            expanded,
            None,
            tree,
            args.checkout,
            base_tree,
            dropped,
            aliases,
            deleted_paths,
            explicit_projects=args.explicit_projects,
        )
        if args.dropped_file_list is not None:
            args.dropped_file_list.write_bytes(
                b"".join(os.fsencode(path) + b"\0" for path in dropped)
            )
        if args.extra_changed_list is not None:
            args.extra_changed_list.write_bytes(
                b"".join(os.fsencode(path) + b"\0" for path in sorted(set(aliases)))
            )
    _write_projects(projects)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
