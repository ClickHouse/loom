#!/usr/bin/env python3
"""Discover and narrow TypeScript projects for scip-typescript.

An umbrella root tsconfig cannot be indexed as a single workspace:
scip-typescript loads every project at once and can exhaust the heap. A root
that only references other projects (typically with `"files": []`) is one, and
so is a root whose `include` reaches directories with their own
`tsconfig.json` — it loads each of them as one program. This helper expands
such a root to its member project directories or explicit tsconfig files, and
on a delta pass keeps only the members that contain a changed path. A change
to a shared config or lockfile falls back to the full member set — as does a
change to any tsconfig except a member's own stop config, the one config
`discover` read and stopped at for that member: any other config may be one
discovery expanded through, however it was reached, and its change adds or
removes members. A TypeScript path that no member owns also keeps the full
set when the window also selects a member or changes a manifest or lockfile.
A window whose only changes are such paths selects none: the merge keeps a
document only from a member that owns it.

A root's members are its references, plus every directory with a tracked
`tsconfig.json` that the root's `include` reaches and its `exclude` does not,
under TypeScript's defaults (`include` means `**/*` when the root names
neither `files` nor `include`, so a `files: []` root still gets only its
references). In a pnpm or yarn workspace each package directory with a
`tsconfig.json` is a member too: `--pnpm-workspaces` indexes every package
`pnpm ls -r` lists today, whether or not the root's `include` reaches it. The
root's own files become one more member, named by a generated config that
extends the root, keeps its options, and excludes the member directories, so
the merge keeps from it only the files no member owns. A root or entry this
pass rejects is logged with its reason, and the pass still exits 0: only a
crash fails it, and nothing drops to the root run without a word.

`plan` turns the selected members into indexer runs. scip-typescript indexes
every project a target references, recursively, in the same process, so one
process per member indexes a shared reference once for each member that
reaches it. The plan runs each project of the members' reference closures
once, a project with references through a generated config that extends it
without them, and lists for the merge which members' walks reached each run.
A referenced project whose documents the merge would drop for every member
that reaches it does not run.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

_HERE = Path(__file__).resolve().parent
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

_TRAILING_COMMA = re.compile(r",(\s*[}\]])")  # string-blind; see strip_trailing_commas

# A generated config beside the one it extends, under a fresh name: `include`
# and `${configDir}` resolve from the same directory, and the leading dot keeps
# it out of `*` globs.
NO_REFERENCES_PREFIX = ".scip-norefs."
# The same shape for the root's own member: it extends the root, so `include`
# and `${configDir}` resolve from the root's directory, and its `exclude` adds
# the member directories, which `extends` does not merge but does overwrite.
ROOT_MEMBER_PREFIX = ".scip-root."
_CONFIG_DIR = "${configdir}"
# TypeScript substitutes this template in exactly this case; `${CONFIGDIR}`
# and `${configdir}` name literal paths.
_CONFIG_DIR_EXACT = "${configDir}"
# TypeScript's own default `exclude`, in effect whenever a config names no
# `exclude` of its own — and a generated config that sets one replaces it.
DEFAULT_EXCLUDE = ("node_modules", "bower_components", "jspm_packages")
_GLOB_CHARS = re.compile(r"[*?]")
# TypeScript resolves a wildcard `include` without descending into a
# dot-prefixed or node_modules directory, at any depth and in the final
# segment too; an entry naming one (`**/.github/*`, `.hidden/*`) still
# reaches it. The span is the guard for the directories a `**/` spans.
_WILDCARD_SPAN = r"(?:(?!\.)(?!node_modules(?:/|$))[^/]+/)*"
_WILDCARD = rf"{_WILDCARD_SPAN}(?!node_modules$)(?!\.)[^/]*$"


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
    """Drop every comma that only precedes a `}` or `]`, outside string
    literals: `"a,]"` is a path, not a trailing comma."""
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
    """A tsconfig's text as a mapping: JSON, else JSONC with its comments and
    trailing commas stripped. A byte order mark is part of the `utf-8-sig`
    encoding every reader here opens a tsconfig with."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = json.loads(strip_trailing_commas(strip_jsonc(text)))
    if not isinstance(data, dict):
        raise ValueError("tsconfig is not a JSON object")
    return data


def load_tsconfig(path: Path) -> dict[str, Any]:
    # `utf-8-sig`: TypeScript reads a file through its byte order mark, and so
    # does every tsconfig reader in the harness — this is the one of them.
    return parse_tsconfig_text(path.read_text(encoding="utf-8-sig"))


def _reject(reason: str, what: object) -> None:
    """Name a root or entry this pass rejects, and why. A member list is a
    decision about the whole tree, so a silent empty one reads as a root the
    harness did not recognise and drops the pass to the root run. Only a crash
    fails it."""
    print(f"scip_ts_projects: {reason}: {what}", file=sys.stderr)


def _reference_path(entry: object) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict) and isinstance(entry.get("path"), str):
        return entry["path"]
    return None


def _project_dir_for_reference(base: Path, rel: str) -> Path | None:
    target = (base / rel).resolve()
    if target.is_file():
        return target.parent
    if target.is_dir():
        return target
    # a missing directory still names a project the harness can skip
    if rel:
        return (base / rel).resolve()
    return None


def _tracked_paths(root: Path) -> list[str] | None:
    """The paths `git` tracks under `root`, or None outside a repository. A
    member is a directory whose tsconfig the commit holds, so a stub or a
    leftover config a killed pass left in the working tree never adds one.
    `core.quotePath=false` and `-z` carry a name whole, and one that is not
    UTF-8 is dropped as the window's list drops it."""
    import subprocess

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


def _tsconfig_dirs(paths: list[str] | None, root: Path) -> list[str]:
    """Every checkout-relative directory holding a tracked `tsconfig.json`,
    sorted shallower first, so a member never nests inside one read earlier.
    Outside a repository the working tree stands in for the commit."""
    dirs: set[str] = set()
    if paths is None:
        for config in root.rglob("tsconfig.json"):
            rel = config.relative_to(root)
            if "node_modules" in rel.parts or any(p.startswith(".") for p in rel.parts[:-1]):
                continue
            dirs.add(posix_path(str(rel.parent)))
    else:
        for name in paths:
            if Path(name).name == "tsconfig.json":
                dirs.add(posix_path(str(Path(name).parent)))
    out = [d or "." for d in dirs]
    return sorted(out, key=lambda d: (d.count("/"), d))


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
    dirs = set()
    for _name, directory, _data in _workspace_packages(root):
        if (directory / "tsconfig.json").is_file():
            dirs.add(posix_path(str(directory.relative_to(root))) or ".")
    dirs.discard(".")
    return sorted(dirs, key=lambda d: (d.count("/"), d))


def _workspace_packages(root: Path) -> list[tuple[str, Path, dict[str, Any]]]:
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from scip_ts_paths import workspace_packages

    return workspace_packages(root)


def _glob_to_regex(pattern: str, guarded: bool = False) -> re.Pattern[str]:
    """A tsconfig `include` or `exclude` entry as a regex over a `/`-separated
    checkout-relative path, matched as TypeScript matches it: `*` and `?` stop
    at a directory, `**/` spans any number of them (zero included), and an
    entry that ends in `/` or holds no glob character names a whole subtree.
    A leading `./` names the config's own directory, as TypeScript reads it,
    and member paths are normalized without it. A lone `*` or `?` never
    crosses a directory, so `src/*.ts` keeps its depth and its suffix —
    completing the entry to `**/*` would let one star span directories and
    drop the extension. An entry whose last segment is a literal directory
    name with no extension — `packages/*/src` — names that subtree too:
    TypeScript reads an extensionless entry as a directory and completes it
    to `**/*`, the same reading its own trailing slash already carries.
    `guarded` is TypeScript's include resolution: a wildcard never names a
    dot-prefixed or node_modules segment, while `exclude` matching does reach
    those files."""
    pattern = _normalize_literal_path(pattern)
    if pattern in ("", ".", "**", "**/*"):
        # `posix_path` strips a `./` prefix, so `./` arrives empty: it, a
        # bare `.` and the wildcard `**/*` all name the config's whole tree.
        # TypeScript reads that wildcard as its default include.
        return re.compile(_WILDCARD if guarded else r"(?:[^/]+/)*[^/]+$")
    _, star, _ = pattern.partition("*")
    if not star and "?" not in pattern:
        tail = "(?:.*)?$" if pattern.endswith("/") else "(?:/.*)?$"
        return re.compile(re.escape(pattern) + tail)
    if pattern.endswith("/"):
        pattern += "**/*"
    else:
        last = pattern.rsplit("/", 1)[-1]
        if last and "." not in last and not _GLOB_CHARS.search(last):
            # `packages/*/src` ends in a literal directory name with no
            # extension: TypeScript appends `**/*` to an extensionless
            # entry that holds a wildcard, so both spellings of the
            # subtree — with and without the trailing slash — reach the
            # sources below it.
            pattern += "/**/*"
    span = _WILDCARD_SPAN if guarded else "(?:[^/]+/)*"
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        if pattern[i] in "*?":
            # TypeScript's dot guard belongs to a path segment that STARTS
            # with a wildcard: `*.ts` skips `.a.ts`, `index*.ts` reaches
            # `index.ts`, and a `**/` span never names a dot directory.
            if guarded and (i == 0 or pattern[i - 1] == "/") and not pattern.startswith("**", i):
                # TypeScript replaces every wildcard with a matcher that
                # names neither a dot-prefixed nor a node_modules segment;
                # an include that NAMES one (`node_modules/pkg/**/*.ts`)
                # still reaches it — only the wildcard is guarded.
                out.append(r"(?!node_modules(?:/|$))(?!\.)")
            if pattern.startswith("**/", i):
                out.append(span)
                i += 3
                continue
            if pattern.startswith("**", i):
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*" if pattern[i] == "*" else "[^/]")
            i += 1
            continue
        out.append(re.escape(pattern[i]))
        i += 1
    return re.compile("".join(out) + "$")


def _normalize_literal_path(path: str) -> str:
    """Resolve the literal path segments of a pattern before matching it, as
    path resolution does: an include entry such as `src/../pkg/**/*.ts` names
    `pkg/**/*.ts`. A `..` after a wildcard stays literal, since that segment's
    match is unknown here, and a trailing slash stays so a directory entry
    keeps naming its whole subtree."""
    path = posix_path(path)
    trailing = path.endswith("/")
    absolute = path.startswith("/")
    out: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == ".." and out and out[-1] != ".." and not _GLOB_CHARS.search(out[-1]):
            out.pop()
            continue
        out.append(part)
    normalized = ("/" if absolute else "") + "/".join(out)
    if trailing and normalized and not normalized.endswith("/"):
        normalized += "/"
    return normalized


def _matchers(data: dict[str, Any], key: str) -> list[re.Pattern[str]]:
    patterns = data.get(key)
    if key == "exclude" and not isinstance(patterns, list):
        patterns = list(DEFAULT_EXCLUDE)
    guarded = key == "include"
    matchers = []
    for entry in patterns or []:
        if not isinstance(entry, str) or not entry:
            continue
        if guarded and entry.startswith(_CONFIG_DIR_EXACT):
            # TypeScript substitutes the template with the config's own
            # directory; member paths resolve there too, so a bare
            # `${configDir}` names the whole tree and `${configDir}/src`
            # is the literal `src`.
            entry = posix_path(entry[len(_CONFIG_DIR_EXACT) :].lstrip("/"))
        matchers.append(_glob_to_regex(entry, guarded))
    return matchers


def _reaches(matchers: list[re.Pattern[str]], rel: str, files: list[str]) -> bool:
    """Whether a pattern reaches the directory `rel`: it names the directory
    itself, or it matches a tracked file under it. TypeScript reaches a
    directory through the files it holds, so `include: ["src/index.ts"]`
    or `include: ["src/index*.ts"]` reaches the member `src` only through a
    file that is actually there."""
    return any(
        matcher.match(rel) or any(matcher.match(name) for name in files) for matcher in matchers
    )


def _excludes(
    excluded: list[re.Pattern[str]],
    reached: list[re.Pattern[str]],
    named: list[re.Pattern[str]],
    rel: str,
    files: list[str],
) -> bool:
    """Whether `exclude` drops the member directory `rel`. A `files` entry
    is in the program however the `exclude` reads — `exclude` filters only
    the include matches — so a member holding a file a `files` entry names
    survives whatever the exclude names. Otherwise TypeScript excludes
    files, not directories: an entry that names the directory itself drops
    it whole, but an entry that names a file (`**/*.test.ts`) only removes
    that file from the root's program — the member survives while a
    surviving source file of the root's program is left under it. A
    tsconfig is never a file of that program: once the exclude has removed
    a file, only a surviving source keeps the member, so a member whose
    only source was excluded drops even when its own tsconfig is
    unexcluded and matches the include. An `include` entry that names the
    directory (`packages/*`) reaches it through its own name, so survival
    there is any surviving source under it, not a per-file include
    match."""
    if any(matcher.match(name) for matcher in named for name in files):
        # A `files` entry names a file that is actually there: TypeScript
        # lists it even when the exclude names its directory, and the
        # member survives through it.
        return False
    if any(matcher.match(rel) for matcher in excluded):
        return True
    # TypeScript prunes a directory an exclude matches: an entry naming an
    # ancestor (`**/x` for `a/x`, `gen*` for `generated`) removes the whole
    # subtree, whatever files the member below it holds.
    parts = rel.split("/")
    if any(
        matcher.match("/".join(parts[:depth]))
        for depth in range(1, len(parts))
        for matcher in excluded
    ):
        return True
    kept = [
        name
        for name in files
        if not any(m.match(name) for m in excluded) and not _pruned_below(excluded, rel, name)
    ]
    if len(kept) == len(files):
        # Nothing of the member is excluded: it survives as an unexcluded
        # member does, through any file it holds — a config included.
        return False
    # The exclude removed a file of the member: it survives only through a
    # surviving source file of the root's program. A config is never a file
    # of that program, however well it matches the include, so a member
    # whose only source was excluded drops even when its tsconfig remains.
    if any(matcher.match(rel) for matcher in reached):
        # The entry names the directory itself (`include: ["packages/*"]`
        # reaches `packages/app` through its own name): any surviving
        # source under the member is a file of the program.
        return not any(name.endswith(TS_SUFFIXES) for name in kept)
    return not any(
        name.endswith(TS_SUFFIXES) and any(matcher.match(name) for matcher in reached)
        for name in kept
    )


def _pruned_below(excluded: list[re.Pattern[str]], rel: str, name: str) -> bool:
    """Whether an exclude prunes a directory between the member `rel` and
    the file `name`: TypeScript prunes a directory an exclude matches, so
    a source below `lib/generated-xyz` leaves the program even though the
    file's own name never matches `**/generated*` — the check must read
    each ancestor below the member, not only the full filename."""
    parts = posix_path(name).split("/")
    start = 0 if rel in ("", ".") else len(posix_path(rel).split("/"))
    return any(
        matcher.match("/".join(parts[:depth]))
        for depth in range(start + 1, len(parts))
        for matcher in excluded
    )


def _tracked_files(tracked: list[str]) -> dict[str, list[str]]:
    """Tracked files grouped under every directory that holds them, the
    files a pattern can reach a candidate directory through: TypeScript
    reaches a directory through any file under it, however deep. Every
    tracked file is a probe: a pattern like `legacy/**/*` reaches a
    directory through its `tsconfig.json` too."""
    out: dict[str, list[str]] = {}
    for name in tracked:
        parts = posix_path(name).split("/")
        for depth in range(1, len(parts)):
            out.setdefault("/".join(parts[:depth]), []).append(name)
    return out


def _tree_files(root: Path, directory: str) -> list[str]:
    """The same grouping outside a repository, where the working tree stands
    in for the commit: the files under one candidate directory, as
    checkout-relative paths the patterns are built to match."""
    base = root / directory
    try:
        return [
            posix_path(str(path.relative_to(root))) for path in base.rglob("*") if path.is_file()
        ]
    except OSError:
        return []


def _declares_files(data: dict[str, Any], config: Path | None = None) -> bool:
    """Whether the config (or its whole `extends` chain) names files of its
    own, so its project indexes something. TypeScript's default is
    `include: ["**/*"]`, which a `files: []` root overrides to nothing."""
    if config is not None:
        files = _effective_files(config)
        include = _effective_include(config)
        if files is None and include is None:
            return True  # the chain names neither: TypeScript's `**/*` default
        return not _declares_no_files({"files": files, "include": include})
    return not _declares_no_files(data)


def _member_dirs(
    data: dict[str, Any], config: Path | None = None
) -> tuple[list[re.Pattern[str]], list[re.Pattern[str]]]:
    """The `include` patterns that reach a member and the `files` entries
    that name files directly: TypeScript's default of `**/*` applies only
    when neither the config nor its `extends` chain names `files` or
    `include`, so a `files: []` root reaches no directory and keeps only
    its references, and a root that only `extends` a base naming `include`
    runs with the inherited list, not the default. The two lists stay
    separate because `exclude` filters only the include matches: a `files`
    entry is in the program whatever the exclude names."""
    if config is not None:
        files = _effective_files(config)
        include = _effective_include(config)
        if files is None and include is None:
            return [re.compile(_WILDCARD)], []  # the chain names neither
        # the program is the union of the two chains; a `files` entry
        # reaches a member only through the exact file it names
        return (
            _matchers({"include": include or []}, "include"),
            _matchers({"include": files or []}, "include"),
        )
    if "files" not in data and "include" not in data:
        return [re.compile(_WILDCARD)], []  # TypeScript's default `**/*`
    return _matchers(data, "include"), _matchers({"include": data.get("files") or []}, "include")


def discover_umbrella_projects(
    checkout: Path, tsconfig: Path | None = None, expanded: set[Path] | None = None
) -> list[str]:
    """Member project directories or explicit tsconfig paths of an umbrella
    root: its references, plus every tracked tsconfig directory its `include`
    reaches and its `exclude` does not, plus every workspace package with a
    tsconfig, plus the root's own files when it has any — an empty list when
    the root names no member at all, which is a regular single project. With
    `expanded`, it also collects each config discovery read and expanded
    through — an umbrella a reference named that is not itself a member —
    so a change to one can count as a walked config change by name."""
    checkout = checkout.resolve()
    root = tsconfig or (checkout / "tsconfig.json")
    if not root.is_file():
        return []
    try:
        data = load_tsconfig(root)
    except (OSError, ValueError, json.JSONDecodeError) as err:
        _reject("root tsconfig is not readable", f"{root} ({err})")
        return []
    return _discover(checkout, root, data, expanded=expanded)


def expanded_config_paths(checkout: Path) -> set[str]:
    """The checkout-relative configs `discover` reads and expands through at
    HEAD: umbrellas a reference named, absent from the member list it
    returns. A change to one adds or removes members, so the filter and the
    config gate must know them by path, not by member name."""
    checkout = checkout.resolve()
    expanded: set[Path] = set()
    discover_umbrella_projects(checkout, expanded=expanded)
    out: set[str] = set()
    for path in expanded:
        with contextlib.suppress(ValueError):
            out.add(posix_path(str(path.relative_to(checkout))))
    return out


def _discover(
    checkout: Path,
    root: Path,
    data: dict[str, Any],
    tracked: list[str] | None = None,
    seen: set[Path] | None = None,
    expanded: set[Path] | None = None,
) -> list[str]:
    if tracked is None:
        tracked = _tracked_paths(checkout)
    files = _tracked_files(tracked) if tracked is not None else None
    # a nested umbrella expands once: a circular `references` chain ends at
    # the config already on the stack, as the expander this replaced did.
    if seen is None:
        seen = set()
    if root.resolve() in seen:
        return []
    seen.add(root.resolve())
    out: list[str] = []

    def add(project: str) -> None:
        # A member owns its directory: an explicit config and that directory
        # are the same project, and a second member over one scope would
        # index it twice. Two explicit configs in one directory are separate
        # projects — merge treats sibling tsconfigs as separate projects,
        # each keeping the documents it emits — so only a sibling config is
        # kept, and a member is still added once however often it arrives.
        if project in ("", ".") or project in out:
            return
        scope = project_scope(project)
        for member in out:
            if project_scope(member) != scope:
                continue
            if project.endswith(".json") and member.endswith(".json"):
                continue
            return
        out.append(project)

    for entry in data.get("references") or []:
        rel = _reference_path(entry)
        if not rel:
            _reject("reference names no path", entry)
            continue
        for member in _reference_members(checkout, root, rel, tracked, seen, expanded):
            add(member)
    reached, named = _member_dirs(data, root)
    # TypeScript's program omits the chain's exclusions, not just the
    # root's own: a member the inherited `exclude` removes must not be
    # selected and run separately. `${configDir}` in an inherited entry
    # substitutes the directory of the config that runs — here the root.
    entries = _effective_exclude(root)
    if entries is None:
        entries = list(DEFAULT_EXCLUDE)
    excluded = [
        _glob_to_regex(posix_path(entry[len(_CONFIG_DIR) :].lstrip("/")))
        if entry.startswith(_CONFIG_DIR_EXACT)
        else _glob_to_regex(entry)
        # an empty entry names no path and is ignored, as _matchers reads it
        for entry in entries
        if entry
    ]
    base = posix_path(os.path.relpath(root.parent, checkout))
    prefix = "" if base in ("", ".") else base + "/"
    for directory in _tsconfig_dirs(tracked, checkout):
        # `include` and `exclude` resolve from the config's own directory.
        rel = posix_path(os.path.relpath(checkout / directory, root.parent))
        if rel in ("", ".") or rel.startswith(".."):
            continue
        under = files.get(directory, []) if files is not None else _tree_files(checkout, directory)
        if prefix:
            # Tracked paths are checkout-relative; the patterns are relative
            # to the config's directory, as `rel` already is.
            under = [name[len(prefix) :] for name in under if name.startswith(prefix)]
        if _excludes(excluded, reached, named, rel, under) or not _reaches(
            [*reached, *named], rel, under
        ):
            continue
        add(directory)
    for directory in _workspace_package_dirs(checkout):
        add(directory)
    if out and root.parent == checkout and _declares_files(data, root):
        # The root's own files are one more member, named by the checkout root
        # and scoped `.`: the merge keeps from it only the files no member owns.
        if "." not in out:
            out.append(".")
    return out


def _reference_members(
    checkout: Path,
    tsconfig: Path,
    rel: str,
    tracked: list[str] | None,
    seen: set[Path] | None = None,
    expanded: set[Path] | None = None,
) -> list[str]:
    """The members a reference names: a nested umbrella expands to its own
    members, a regular project is its directory or its explicit config file."""
    base = tsconfig.resolve().parent
    explicit: Path | None = (base / rel).resolve() if rel.endswith(".json") else None
    if explicit is not None and explicit.is_file():
        member_tsconfig = explicit
        project_dir = explicit.parent
    else:
        project_dir = _project_dir_for_reference(base, rel)
        if project_dir is None:
            _reject("reference names no project", rel)
            return []
        member_tsconfig = project_dir / "tsconfig.json"
    if member_tsconfig.is_file():
        try:
            member = load_tsconfig(member_tsconfig)
        except (OSError, ValueError, json.JSONDecodeError) as err:
            _reject("member tsconfig is not readable", f"{member_tsconfig} ({err})")
            member = {}
        if _is_solution_config(member):
            if expanded is not None:
                expanded.add(member_tsconfig)
            stack = set() if seen is None else seen
            # once expanded, the config stays on the walk: a cycle hit or a
            # finished expansion alike keeps it recognised, as the expander
            # this replaced did — a sibling reference that leads back here
            # ends at the seen config instead of re-entering it.
            return _discover(checkout, member_tsconfig, member, tracked, stack, expanded)
    try:
        if explicit is not None and explicit.is_file():
            return [posix_path(str(explicit.relative_to(checkout)))]
        return [posix_path(str(project_dir.relative_to(checkout)))]
    except ValueError:
        # a reference outside the checkout is a project the indexer cannot run
        _reject("reference is outside the checkout", rel)
        return []


def _is_solution_config(data: dict[str, Any]) -> bool:
    """A config with references and no files of its own: a solution-style
    member, whose own project is never indexed and whose references are."""
    references = data.get("references")
    if not isinstance(references, list) or not references:
        return False
    return not _declares_files(data)


def is_umbrella_tsconfig(data: dict[str, Any]) -> bool:
    """A solution-style umbrella: a config with references and no files of
    its own, the shape `discover_umbrella_projects` expands."""
    return _is_solution_config(data)


class ProjectRun(NamedTuple):
    """One scip-typescript process over the project of `config`, named by
    `target`. With `drop_references` the process gets instead a generated config
    that extends `config` without its references, which `write_plan` creates.

    `own` says the member ran alone in a single process before, so an empty run
    is still a failure; it is one question. `exclusive` says the run is a
    member's own project that no other member's merge reads, so a failure takes
    only that member's rows: another question, asked of the merge's pairs."""

    target: str
    config: Path
    drop_references: bool = False
    own: bool = False
    exclusive: bool = False


def _indexer_config(checkout: Path, root: str) -> Path:
    """The tsconfig scip-typescript reads for a project argument, as its
    `indexSingleProject` resolves it: a directory's tsconfig.json, else the path."""
    path = Path(os.path.normpath(os.path.join(checkout, root)))
    return path / "tsconfig.json" if path.is_dir() else path


def _declares_no_files(data: dict[str, Any]) -> bool:
    files = data.get("files")
    include = data.get("include")
    return (files == [] and include in (None, [])) or (files is None and include == [])


def _walk_references(checkout: Path, root: str, seen: set[str]) -> Iterator[tuple[str, bool]]:
    """Yield (project, has references) in the order scip-typescript 0.4.0
    indexes them for one target: references first, depth first, each argument
    string once per process. A reference is the absolute path it names."""
    if root in seen:
        return
    seen.add(root)
    config = _indexer_config(checkout, root)
    if not config.is_file():
        return
    try:
        data: dict[str, Any] | None = load_tsconfig(config)
    except (OSError, ValueError):
        data = None  # the indexer fails on it, as it does inside a member's process
    references = []
    for entry in (data or {}).get("references") or []:
        rel = _reference_path(entry)
        if rel:
            references.append(os.path.normpath(os.path.join(config.parent, rel)))
    for reference in references:
        yield from _walk_references(checkout, reference, seen)
    if data is None or not _declares_no_files(data):
        yield root, bool(references)


def _extends_specs(data: dict[str, Any]) -> list[str]:
    """The `extends` entries of a config, in order, as strings only."""
    extends = data.get("extends") or []
    return [extends] if isinstance(extends, str) else [e for e in extends if isinstance(e, str)]


def _extended_config(config: Path, spec: str) -> Path | None:
    """The file an `extends` entry names, found as TypeScript finds a relative
    path or a config under node_modules by its path; None otherwise."""
    if spec.startswith(".") or os.path.isabs(spec):
        path = Path(os.path.normpath(os.path.join(config.parent, spec)))
        candidates = [path, path.with_name(path.name + ".json")]
    else:
        candidates = []
        for parent in (config.parent, *config.parent.parents):
            base = parent / "node_modules" / spec
            candidates += [base, base.with_name(base.name + ".json"), base / "tsconfig.json"]
    return next((path for path in candidates if path.is_file()), None)


def _files_stay_in(config: Path, directory: Path, seen: set[Path] | None = None) -> bool:
    """Whether every `files` and `include` entry of `config` and the configs it
    extends lies in `directory`, so every document the project emits does.
    False when an extended config cannot be found or read."""
    seen = set() if seen is None else seen
    if config in seen:
        return True
    seen.add(config)
    try:
        data = load_tsconfig(config)
    except (OSError, ValueError):
        return False
    for entry in [*(data.get("files") or []), *(data.get("include") or [])]:
        if not isinstance(entry, str):
            return False
        if entry.startswith(_CONFIG_DIR_EXACT):
            entry = str(directory) + entry[len(_CONFIG_DIR) :]
        fixed = _GLOB_CHARS.split(entry, maxsplit=1)[0]
        path = os.path.normpath(os.path.join(config.parent, fixed))
        if path != str(directory) and not path.startswith(str(directory) + os.sep):
            return False
    extends = data.get("extends") or []
    for spec in [extends] if isinstance(extends, str) else extends:
        base = _extended_config(config, spec) if isinstance(spec, str) else None
        if base is None or not _files_stay_in(base, directory, seen):
            return False
    return True


def scope_specificity(project: str) -> int:
    """Longer directory scopes win. The root scope '.' has length 1, which
    would otherwise tie a one-character member directory such as 'a'."""
    scope = project_scope(project)
    return 0 if scope in (".", "") else len(scope)


def _merge_can_keep(checkout: Path, config: Path, member: str, known: list[str]) -> bool:
    """Whether the merge can keep, for `member`, a document `config`'s project
    emits. When all of them lie in the project's directory, it cannot if that
    directory is outside the member's scope, or inside a known member more
    specific than `member`: that member owns every one of them."""
    if not config.is_relative_to(checkout) or not _files_stay_in(config, config.parent):
        return True
    directory = posix_path(str(config.parent.relative_to(checkout))) or "."
    scope = project_scope(member)
    if not project_owns(member, directory) and not project_owns(directory, scope):
        return False
    return not any(
        project_owns(other, directory) and scope_specificity(other) > scope_specificity(member)
        for other in known
    )


def plan_project_runs(
    checkout: Path, targets: list[str], known: list[str] | None = None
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
    member_of = {_indexer_config(checkout, target): target for target in targets}
    runs: list[ProjectRun] = []
    own_config: list[bool] = []
    run_of: dict[Path, int] = {}
    merge: list[tuple[int, str]] = []
    for target in targets:
        if _is_root_member(target):
            # The root's own member runs the generated config that extends the
            # root without its references and excludes the member directories,
            # so its walk is its own project alone — and ownership never drops
            # it: the files it keeps are exactly those no member owns.
            config = _indexer_config(checkout, target)
            if not config.is_file():
                continue
            if config not in run_of:
                run_of[config] = len(runs)
                # It never ran alone before, so its empty is a real empty (the
                # members covered the root's `include`); and its files are the
                # ones no member owns, which no other member's index holds, so
                # a failure here is the pass's, not one member's.
                runs.append(ProjectRun(target, config, drop_references=True))
                own_config.append(False)
            merge.append((run_of[config], target))
            continue
        for root, has_references in _walk_references(checkout, target, set()):
            config = _indexer_config(checkout, root)
            if not _merge_can_keep(checkout, config, target, known):
                continue
            if config not in run_of:
                run_of[config] = len(runs)
                target_of_run = member_of.get(config, root)
                run = _project_run(checkout, target_of_run, config, has_references)
                # Only a member without references ran alone before: an empty one failed then too.
                # The root's own member never ran alone, and its empty is a real
                # empty: the members covered the root's `include`.
                runs.append(
                    run._replace(
                        own=config in member_of
                        and not run.drop_references
                        and not _is_root_member(target_of_run)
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


def _is_root_member(target: str) -> bool:
    """The member named by the checkout root: the root's own files."""
    return posix_path(target).rstrip("/") in (".", "")


def _write_without_references(config: Path) -> Path:
    """Create a config that extends `config`, beside it under a fresh name: a
    file already in the tree is never overwritten, and the harness removes only
    the file created here."""
    return _write_generated(config, NO_REFERENCES_PREFIX, {"extends": f"./{config.name}"})


def _relocate_entry(entry: str, base_dir: Path, config_dir: Path) -> str:
    """An inherited `exclude` entry against the directory of the config that
    runs it. A plain entry is relative to the file declaring it, so it is
    rewritten against that directory; a `${configDir}` entry is the
    template TypeScript substitutes with the COMPILING config's directory,
    and the generated member sits beside the config that runs it, so the
    template already means the right tree — joining it with the base's
    directory would exclude a path beside the base instead."""
    if entry.startswith(_CONFIG_DIR_EXACT):
        return posix_path(entry)
    return posix_path(
        os.path.normpath(os.path.relpath(os.path.join(str(base_dir), entry), config_dir))
    )


def _effective_list(
    config: Path,
    key: str,
    stack: set[Path] | None,
    memo: dict[tuple[Path, str], list[str] | None] | None,
) -> list[str] | None:
    """The `key` list a run over `config` gets, as entries relative to
    `config`'s own directory: TypeScript overwrites `exclude`, `include`
    and `files` through `extends` rather than merging them, so the LAST
    base of an `extends` list that names one wins — an empty one
    included — while a chain that names none anywhere returns `None`
    (its caller applies the field's own default). A base declares its
    paths against its own directory, so an inherited entry is rewritten
    against `config`'s directory here — the generated root member sits
    beside the root, not beside the base that named the entry. A base
    reached by two branches is a diamond, not a cycle: `stack` holds
    only the configs still being expanded (the cycle guard), while
    `memo` keeps each resolved answer so a shared base still counts in
    last position."""
    stack = set() if stack is None else stack
    memo = {} if memo is None else memo
    memo_key = (config, key)
    if config in stack:
        # still being expanded: a cycle, not a diamond — the chain falls
        # through to the next base, as a base that names none does.
        return None
    if memo_key in memo:
        # already resolved on another branch: a shared base is a diamond,
        # not a cycle — its answer still counts where it sits last.
        return memo[memo_key]
    stack.add(config)
    try:
        data = load_tsconfig(config)
    except (OSError, ValueError):
        # A base that cannot be read names no list: the chain falls
        # through to the next base, and the default applies at the top,
        # relative to the config that runs — not to this unreadable base.
        answer: list[str] | None = None
    else:
        # A present list — even an empty one — is the chain's answer:
        # TypeScript overwrites the field through `extends`, so a root
        # that sets `exclude: []` clears what it would inherit.
        listed = data.get(key)
        if isinstance(listed, list):
            answer = [e for e in listed if isinstance(e, str)]
        else:
            # The last base that names a list wins; a base that names none
            # — or cannot be read as naming one — must not stop the search.
            inherited: list[str] | None = None
            extends = data.get("extends") or []
            for spec in [extends] if isinstance(extends, str) else extends:
                base = _extended_config(config, spec) if isinstance(spec, str) else None
                if base is None:
                    continue
                entries = _effective_list(base, key, stack, memo)
                if entries is None:
                    continue
                inherited = [_relocate_entry(e, base.parent, config.parent) for e in entries]
            answer = inherited
    stack.discard(config)
    memo[memo_key] = answer
    return answer


def _effective_exclude(
    config: Path,
    stack: set[Path] | None = None,
    memo: dict[tuple[Path, str], list[str] | None] | None = None,
) -> list[str] | None:
    """The `exclude` a run over `config` gets (see `_effective_list`). A
    chain that names none gets TypeScript's own default at the top — a
    generated config that sets `exclude` replaces the default too, so it
    must carry it when the chain names none of its own, together with
    the compiler's output directories (`_default_exclude`)."""
    answer = _effective_list(config, "exclude", stack, memo)
    if answer is None and stack is None:
        answer = _default_exclude(config)
    return answer


def _effective_files(config: Path) -> list[str] | None:
    """The `files` a run over `config` gets, entries relative to its own
    directory; None when the whole chain names none. TypeScript resolves
    `files` and `include` as TWO chains over `extends` — only the same
    field replaces (tsc 5.9.3: a root `files: ["main.ts"]` over a base
    `include: ["../keep/**/*.ts"]` lists `main.ts` AND `keep/b.ts`) —
    and the program is the union of the two resolved lists."""
    return _effective_list(config, "files", None, {})


def _effective_include(config: Path) -> list[str] | None:
    """The `include` a run over `config` gets (see `_effective_files`)."""
    return _effective_list(config, "include", None, {})


def _declared_output(
    config: Path,
    key: str,
    memo: dict[Path, dict[str, tuple[Path, str] | None]],
    stack: frozenset[Path] = frozenset(),
) -> tuple[Path, str] | None:
    """The `compilerOptions` output directory a run over `config` gets, as
    the raw entry WITH the file that declared it: the LAST base of an
    `extends` list that names one wins (tsc 5.9.3 omits an inherited
    `outDir: "../pkg"` from the root). The caller resolves the entry —
    against the declaring file, except a `${configDir}` entry, which
    substitutes the COMPILING config's directory and must reach the
    caller unjoined, as an inherited exclude does. A cycle or an
    unreadable base falls through, as for the lists."""
    memo = {} if memo is None else memo
    if config in stack:
        return None  # a cycle: falls through, as a base that names none does
    if config in memo:
        return memo[config].get(key)
    try:
        data = load_tsconfig(config)
    except (OSError, ValueError):
        data = {}
    declared: tuple[Path, str] | None = None
    for spec in _extends_specs(data):
        base = _extended_config(config, spec)
        if base is None:
            continue
        found = _declared_output(base, key, memo, stack | {config})
        if found is not None:
            declared = found  # the LAST naming base wins
    options = data.get("compilerOptions")
    value = options.get(key) if isinstance(options, dict) else None
    if isinstance(value, str) and value:
        declared = (config, value)
    memo.setdefault(config, {})[key] = declared
    return declared


def _default_exclude(config: Path) -> list[str]:
    """TypeScript's default `exclude` for a run over `config`: the three
    package directories plus the compiler's own output directories —
    `outDir` and `declarationDir` — which the default omits as well
    (tsc 5.9.3 leaves `pkg/a.ts` out of the program of a config naming
    only `outDir: "pkg"`). A plain entry declares its path against its
    own file and is rewritten against `config`; a `${configDir}` entry
    substitutes `config`'s own directory, wherever it was declared."""
    out = list(DEFAULT_EXCLUDE)
    for key in ("outDir", "declarationDir"):
        declared = _declared_output(config, key, {})
        if declared is None:
            continue
        base, entry = declared
        if entry.startswith(_CONFIG_DIR_EXACT):
            entry = posix_path(os.path.normpath(entry[len(_CONFIG_DIR_EXACT) :].lstrip("/")))
        elif base != config:
            entry = posix_path(
                os.path.normpath(
                    os.path.relpath(os.path.join(str(base.parent), entry), config.parent)
                )
            )
        else:
            entry = posix_path(os.path.normpath(entry))
        if entry and entry not in out:
            out.append(entry)
    return out


def _write_root_member(config: Path, members: list[str]) -> Path:
    """Create the root's own member beside `config`: it extends the root, so
    the run reads the root's files with the root's options and no references
    (`extends` does not inherit them), and its `exclude` adds the member
    directories to the root's own — the run indexes only files no member owns,
    and reads as empty when the members cover the root's `include`. The
    generated `exclude` replaces TypeScript's default, so it starts from the
    exclude the root actually runs with, default included."""
    exclude = _effective_exclude(config)
    if exclude is None:
        # The whole chain names no exclude: the generated exclude replaces
        # TypeScript's default, so it must carry the default itself — the
        # package directories and the compiler's output directories.
        exclude = _default_exclude(config)
    spec: dict[str, Any] = {"extends": f"./{config.name}", "exclude": exclude}
    try:
        own = load_tsconfig(config)
    except (OSError, ValueError):
        own = {}
    for key in ("files", "include"):
        if isinstance(own.get(key), list):
            continue  # `extends` already inherits the root's own field
        entries = _effective_list(config, key, None, {})
        if entries is not None:
            # Only the chain names this field: the generated config carries
            # its entries rewritten against the root — the run reads the
            # same program.
            spec[key] = [_relocate_entry(e, config.parent, config.parent) for e in entries]
    for member in members:
        scope = project_scope(member)
        if scope not in (".", ""):
            entry = f"./{scope}"
            if entry not in exclude:
                exclude.append(entry)
    spec["exclude"] = exclude
    return _write_generated(config, ROOT_MEMBER_PREFIX, spec)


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


def write_plan(
    checkout: Path, targets: list[str], known: list[str] | None = None
) -> list[tuple[str, ...]]:
    """Write the generated configs and return the plan as records of fields:
    `("config", path)` for each file written, `("index", run, target, own, exclusive)`
    for each run (own is 1 for a member that ran alone before, whose empty run still
    fails the pass; exclusive is 1 for a member's own project no other member's merge
    reads, whose failure is that member's alone) and `("merge", run, member)` in merge
    order.

    A field is a path — a member directory or a generated config — so the caller writes
    them NUL-terminated: a tab or a newline in a directory's name is a byte of the path,
    not a field break, and a tab-separated plan cut `packages/li<TAB>b` at the tab."""
    checkout = Path(os.path.abspath(checkout))
    runs, merge = plan_project_runs(checkout, targets, known)
    records: list[tuple[str, ...]] = []
    index: list[tuple[str, ...]] = []
    written: list[Path] = []
    others = [
        member
        for member in (known if known is not None else targets)
        if not _is_root_member(member)
    ]
    try:
        for i, run in enumerate(runs):
            target = run.target
            if _is_root_member(run.target) and run.config == checkout / "tsconfig.json":
                # The root's own member: a generated config that extends the
                # root (no references) and excludes the member directories, so
                # the run keeps only the files no member owns.
                generated = _write_root_member(run.config, others)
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
    records.extend(("merge", str(i), member) for i, member in merge)
    return records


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
        parent = str(Path(path).parent)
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


def is_typescript_path(relpath: str) -> bool:
    name = posix_path(relpath)
    return name.endswith(TS_SUFFIXES)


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
    """A package manifest, lockfile, or tsconfig that can change resolution."""
    name = Path(posix_path(relpath)).name
    if name in LOCKFILE_NAMES or name in ROOT_SHARED_NAMES:
        return True
    return name.startswith("tsconfig") and name.endswith(".json")


def is_member_config_change(
    relpath: str, projects: list[str], expanded: set[str] | None = None
) -> bool:
    """A change that can rebuild a member: `is_project_config_change`, an
    explicit member's own config whatever it is named (`app/build.json`,
    `web/jsconfig.json`), or a config `discover` expanded through at HEAD
    (`expanded`) — the same set the selector treats as a member's own or a
    walked change, deleted cases included: a deleted member config is that
    member's own change, and the member survives discovery as a phantom (a
    reference to a missing target is still a member), so the pass reindexes
    it, the indexer fails it, and its rows stay as skipped — as for a
    deleted `tsconfig.json`. A member *directory* named `x.json` cannot
    collide: its changes ride under `x.json/`, never as the bare path."""
    return (
        is_project_config_change(relpath)
        or posix_path(relpath) in {_member_stop_config(project) for project in projects}
        or (expanded is not None and posix_path(relpath) in expanded)
    )


def is_index_trigger(relpath: str) -> bool:
    """A path that should select its owning member for (re)indexing."""
    return is_typescript_path(relpath) or is_project_config_change(relpath)


def _member_stop_config(project: str) -> str:
    """The config `discover` reads and stops at for a member: the explicit
    file a member named by a config is, or the directory member's own
    `tsconfig.json`."""
    path = posix_path(project)
    return path if path.endswith(".json") else f"{path.rstrip('/')}/tsconfig.json"


def _walked_config_change(
    projects: list[str],
    relpath: str,
    base_configs: dict[str, dict[str, Any]] | None = None,
    expanded: set[str] | None = None,
) -> bool:
    """A tsconfig `discover` may have walked, whose change adds or removes
    members, so it counts as shared. Discovery reads every config a reference
    names and expands each umbrella it finds, and a reference may name a config
    beside or below a member: a root config may reference `configs/tsconfig.json`
    whose own references name sibling directories, or `app/hub` inside the
    member `app`, whose references name members outside `app`. Without the tree
    the selector cannot tell an umbrella from a leaf, so any config below a
    member's scope is a walked one unless it is exactly the config discovery
    stopped at for some member — the member's own `tsconfig.json`, or the
    explicit file a member named by a config is (any `.json`: discovery names
    a member by whatever explicit reference it holds). A config below no member's
    scope is a walked one too: a nested umbrella in a member's ancestor
    directory or a sibling umbrella beside the members. A config `discover`
    expanded through at HEAD — `expanded`, its paths — is one by name: it is
    absent from the member list, its name may be no tsconfig, and its change
    swaps the members it expands. A stop config selects
    only its member: it is a leaf now (a member's own config is the config
    discovery stopped at, never one it expanded through), so its change adds
    and removes no member — unless it was an umbrella at BASE, the collapse
    case: the change retired the members it expanded there, and only the full
    set retires their rows. `base_configs` holds each changed config's parsed
    content at BASE; without it the selector cannot tell a collapsed hub from
    a leaf that always was one, so it falls back to the tree shape: a stop
    config below another member's scope (a nested hub that collapsed) stays a
    walked one, and a stop config at the root or in its own member's directory
    stays narrow."""
    path = posix_path(relpath)
    name = Path(path).name
    stop = next((p for p in projects if path == _member_stop_config(p)), None)
    if stop is None:
        if expanded is not None and path in expanded:
            return True
        if base_configs is not None and is_umbrella_tsconfig(base_configs.get(path, {})):
            # a hub the window deleted: it expanded members at BASE, and the
            # pass that drops it retires their rows as a full pass
            return True
        return "/" in path and name.startswith("tsconfig") and name.endswith(".json")
    if base_configs is not None:
        base = base_configs.get(path)
        # absent at BASE: the member existed there too (a reference to a
        # directory without a tsconfig is still a member), so its change
        # retires no member; a leaf at BASE was a member there too.
        return base is not None and is_umbrella_tsconfig(base)
    if "/" not in path:
        return False  # a root tsconfig is shared already; without BASE the
        # selector cannot tell a root member that collapsed from one that
        # always was a leaf
    directory = posix_path(str(PurePosixPath(path).parent))
    return any(
        (scope := project_scope(project)) not in ("", ".")
        and project != stop
        and (directory == scope or directory.startswith(scope + "/"))
        for project in projects
    )


def _base_config(checkout: Path, base_rev: str, relpath: str) -> dict[str, Any] | None:
    """The config's parsed content at BASE, or None when BASE holds no
    readable copy of it (the file is new, git cannot read the rev, or it is
    not a JSON object — a fixture like `[1, 2]` is no config, as
    `load_tsconfig` also refuses)."""
    proc = subprocess.run(
        ["git", "-C", str(checkout), "show", f"{base_rev}:{relpath}"],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(_TRAILING_COMMA.sub(r"\1", strip_jsonc(proc.stdout.decode("utf-8"))))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def select_projects_for_delta(
    projects: list[str],
    changed_paths: list[str],
    base_configs: dict[str, dict[str, Any]] | None = None,
    expanded: set[str] | None = None,
) -> list[str]:
    """Projects to index for this window. Shared config/lockfile changes keep
    the full set, and so does a config `discover` walked, however it was
    reached, one it expanded through at HEAD (`expanded`, see
    `_walked_config_change`), or one that was an umbrella at BASE (see
    `_walked_config_change`; `base_configs` is their content at BASE, keyed by
    normalized path). A TypeScript path that no named
    project owns keeps the full set when the window also selects a project or
    changes a manifest or
    lockfile, and selects none when the window holds nothing else: the merge
    would drop it from every member's index.

    A non-TypeScript, non-config change inside a member (a README, for
    example) does not select that member.
    """
    if not projects:
        return []
    if any(is_shared_change(path) for path in changed_paths) or any(
        _walked_config_change(projects, path, base_configs, expanded) for path in changed_paths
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
            for path in changed_paths
        )
    ]
    unowned_ts = [
        path
        for path in changed_paths
        if is_typescript_path(path) and not any(project_owns(project, path) for project in projects)
    ]
    if unowned_ts and (
        selected or any(is_member_config_change(path, projects, expanded) for path in changed_paths)
    ):
        # The converter reads definition kinds from the members it is given, so a
        # narrower set would write fewer `calls` edges for the owned files than the
        # full set does; an unowned manifest rebuilds every member, as before.
        return list(projects)
    return selected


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
    filt.add_argument("--checkout", type=Path, help="checkout to read BASE configs from")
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
        expanded_members = expanded_config_paths(args.checkout) if args.checkout else set()
        return (
            0
            if any(is_member_config_change(path, projects, expanded_members) for path in changed)
            else 1
        )
    else:
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        delta_expanded = expanded_config_paths(args.checkout) if args.checkout else None
        base_configs: dict[str, dict[str, Any]] | None = None
        if args.base_rev and args.checkout is not None:
            # A config that was an umbrella at BASE and is a member's stop
            # config now collapsed the hub; one that is no config of any
            # member now was an expanded hub the window deleted. Either way
            # only the full set retires the members it expanded at BASE.
            base_configs = {}
            stop_configs = {_member_stop_config(p) for p in args.projects}
            for path in changed:
                path = posix_path(path)
                name = Path(path).name
                # only configs: a JSON fixture in the window is not one, and
                # loading it would hand a list to the umbrella test
                if (name.startswith("tsconfig") and name.endswith(".json")) or (
                    name.endswith(".json")
                    and (path in stop_configs or path in (delta_expanded or set()))
                ):
                    parsed = _base_config(args.checkout, args.base_rev, path)
                    if parsed is not None:
                        base_configs[path] = parsed
        projects = select_projects_for_delta(
            list(args.projects), changed, base_configs, delta_expanded
        )
    # One NUL-terminated path per record: a member directory is a path, so a space, a
    # tab or a newline in it is a byte of the name, not a record break. The shell loads
    # the list with `mapfile -t -d ''`.
    for project in projects:
        sys.stdout.buffer.write(os.fsencode(project) + b"\0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
