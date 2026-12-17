#!/usr/bin/env python3
"""Discover and narrow TypeScript projects for scip-typescript.

An umbrella (solution-style) root tsconfig — one that only references other
projects, typically with `"files": []` — cannot be indexed as a single
workspace: scip-typescript loads every referenced project at once and can
exhaust the heap. This helper expands that root to its member project
directories or explicit tsconfig files, and on a delta pass keeps only the
members that contain a changed path. A change to a shared config or lockfile
falls back to the full member set — as does a change to any tsconfig except a
member's own stop config, the one config `discover` read and stopped at for
that member: any other config may be one discovery expanded through, however
it was reached, and its change adds or removes members. A TypeScript path
that no member owns also keeps the full set when the window also selects a
member or changes a manifest or lockfile. A window whose only changes are such
paths selects none: the merge keeps a document only from a member that owns
it.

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

_TRAILING_COMMA = re.compile(r",(\s*[}\]])")

# A generated config beside the one it extends, under a fresh name: `include`
# and `${configDir}` resolve from the same directory, and the leading dot keeps
# it out of `*` globs.
NO_REFERENCES_PREFIX = ".scip-norefs."
_CONFIG_DIR = "${configdir}"
_GLOB_CHARS = re.compile(r"[*?]")
_GLOB_RE: dict[str, re.Pattern[str]] = {}
_IMPLICIT_EXCLUDE = "(?!(?:node_modules|bower_components|jspm_packages)(?:/|$))"


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """A TypeScript `include` glob as a regex over a `/`-separated path: `*` and
    `?` stay inside one path component and `**` is recursive only as a whole
    component. A component-start `*`, `?` or `**` does not match a dot-leading
    component unless the pattern spells the dot literally, and a wildcard
    component does not descend into node_modules, bower_components or
    jspm_packages, as TypeScript's file include matcher does."""
    regex = _GLOB_RE.get(pattern)
    if regex is None:
        parts: list[str] = []
        i, n = 0, len(pattern)
        while i < n:
            at_component_start = i == 0 or pattern[i - 1] == "/"
            if at_component_start:
                end = pattern.find("/", i)
                component = pattern[i:] if end < 0 else pattern[i:end]
                if component != "**" and _GLOB_CHARS.search(component):
                    parts.append(_IMPLICIT_EXCLUDE)
            if pattern.startswith("**/", i) and at_component_start:
                parts.append(f"(?:{_IMPLICIT_EXCLUDE}[^./][^/]*/)*")
                i += 3
            elif pattern.startswith("**", i) and at_component_start and i + 2 == n:
                parts.append(f"(?:{_IMPLICIT_EXCLUDE}[^./][^/]*/)*{_IMPLICIT_EXCLUDE}[^./][^/]*")
                i += 2
            elif pattern[i] == "*":
                # A component-start `*` may match nothing (`*foo.ts` names
                # `foo.ts`), but a wildcard-led component cannot match a
                # dot-leading name: `*.helper.ts` leaves `.helper.ts` alone.
                # A double-star run at the component start keeps the earlier
                # component-glob shape (`**.ts` still names `.helper.ts`).
                if at_component_start and not pattern.startswith("**", i):
                    parts.append("(?=[^./])[^/]*")
                elif at_component_start:
                    parts.append("(?:[^./][^/]*)?")
                else:
                    parts.append("[^/]*")
                i += 1
            elif pattern[i] == "?":
                parts.append("[^./]" if at_component_start else "[^/]")
                i += 1
            else:
                parts.append(re.escape(pattern[i]))
                i += 1
        regex = re.compile("^" + "".join(parts) + "$", re.DOTALL)
        _GLOB_RE[pattern] = regex
    return regex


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


def load_tsconfig(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        stripped = _TRAILING_COMMA.sub(r"\1", strip_jsonc(text))
        data = json.loads(stripped)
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


def discover_umbrella_projects(
    checkout: Path, tsconfig: Path | None = None, expanded: set[Path] | None = None
) -> list[str]:
    """Member project directories or explicit tsconfig paths of an umbrella
    root, or an empty list if the root tsconfig is a regular project. With
    `expanded`, it also collects each config discovery read and expanded
    through — an umbrella a reference named that is not itself a member —
    so a change to one can count as a walked config change by name."""
    checkout = checkout.resolve()
    root = tsconfig or (checkout / "tsconfig.json")
    if not root.is_file():
        return []
    try:
        data = load_tsconfig(root)
    except (OSError, ValueError, json.JSONDecodeError):
        return []
    if not is_umbrella_tsconfig(data):
        return []
    return _expand_references(checkout, root, data, seen=set(), expanded=expanded)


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


def _expand_references(
    checkout: Path,
    tsconfig: Path,
    data: dict,
    seen: set[Path],
    expanded: set[Path] | None = None,
) -> list[str]:
    checkout = checkout.resolve()
    tsconfig = tsconfig.resolve()
    if tsconfig in seen:
        return []
    seen.add(tsconfig)
    base = tsconfig.parent
    out: list[str] = []
    for entry in data.get("references") or []:
        rel = _reference_path(entry)
        if not rel:
            continue
        explicit = (base / rel).resolve() if rel.endswith(".json") else None
        if explicit is not None and explicit.is_file():
            member_tsconfig = explicit
            project_dir = explicit.parent
        else:
            project_dir = _project_dir_for_reference(base, rel)
            if project_dir is None:
                continue
            member_tsconfig = project_dir / "tsconfig.json"
        if member_tsconfig.is_file():
            try:
                member = load_tsconfig(member_tsconfig)
            except (OSError, ValueError, json.JSONDecodeError):
                member = {}
            if is_umbrella_tsconfig(member):
                if expanded is not None:
                    expanded.add(member_tsconfig)
                out.extend(
                    _expand_references(checkout, member_tsconfig, member, seen, expanded=expanded)
                )
                continue
        try:
            if explicit is not None and explicit.is_file():
                rel_proj = str(explicit.relative_to(checkout))
            else:
                rel_proj = str(project_dir.relative_to(checkout))
        except ValueError:
            continue
        if rel_proj in (".", ""):
            continue
        if rel_proj not in out:
            out.append(rel_proj)
    return out


class ProjectRun(NamedTuple):
    """One scip-typescript process over the project of `config`, named by
    `target`. With `drop_references` the process gets instead a generated config
    that extends `config` without its references, which `write_plan` creates.

    `own` says the member ran alone in a single process before, so an empty run
    is still a failure; it is one question. `exclusive` says the run is a
    member's own project that no other member's merge reads, so a failure takes
    only that member's rows: another question, asked of the merge's pairs.
    `emitter` names the project that actually emitted the run's documents,
    separate from the member whose reference walk followed it into the merge."""

    target: str
    config: Path
    drop_references: bool = False
    own: bool = False
    exclusive: bool = False
    emitter: str = ""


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


def _entry_container(entry: str, config_parent: Path) -> tuple[str, str]:
    """(`fixed`, `container`) for a `files`/`include` `entry` read from a config
    in `config_parent`: `fixed` is the literal directory part before the path
    component holding the first glob character — the whole entry for a fixed
    entry — so the globbed component, leading dot included, stays in
    `entry[len(fixed):]`; `container` is the deepest directory every file the
    entry can name sits in. The globbed component's parent contains it, not the
    fixed part's own normalized path: `../app*.ts` from member `app` names the
    sibling `app-extra.ts`, `../shared/.*.ts` keeps its dot in `shared`, and
    `.*` names hidden files in the config's own directory, not its parent."""
    normalized = entry.replace(chr(92), "/")
    glob = _GLOB_CHARS.search(normalized)
    if glob is None:
        return normalized, os.path.normpath(os.path.join(config_parent, normalized))
    fixed = normalized[: glob.start()]
    slash = max(fixed.rfind("/"), fixed.rfind(os.sep))
    directory = fixed[: slash + 1] if slash >= 0 else ""
    path = os.path.normpath(os.path.join(config_parent, directory or "."))
    return directory, path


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
        if entry.lower().startswith(_CONFIG_DIR):
            entry = str(directory) + entry[len(_CONFIG_DIR) :]
        _, path = _entry_container(entry, config.parent)
        if path != str(directory) and not path.startswith(str(directory) + os.sep):
            return False
    extends = data.get("extends") or []
    for spec in [extends] if isinstance(extends, str) else extends:
        base = _extended_config(config, spec) if isinstance(spec, str) else None
        if base is None or not _files_stay_in(base, directory, seen):
            return False
    return True


def _entry_matches(path: str, entry: str) -> bool:
    """Whether a checkout-relative `path` is one a checkout-relative
    `files`/`include` `entry` can name. A glob entry matches as TypeScript's
    include glob does (`*`/`?` stay inside one path component, `**` spans
    components); a fixed entry is a directory or an exact file."""
    p = posix_path(path)
    entry = posix_path(entry)
    if _GLOB_CHARS.search(entry):
        return _glob_regex(entry).match(p) is not None
    if entry in ("", "."):
        return True
    return p == entry or p.startswith(entry + "/")


def _entries_outside_directory(
    config: Path,
    directory: Path,
    checkout: Path,
    data: dict[str, Any],
    seen: set[Path] | None = None,
) -> list[str] | None:
    """`_outside_entries` over already parsed config `data`, for a config whose
    content comes from another revision or from discovery rather than HEAD."""
    seen = set() if seen is None else seen
    config = Path(os.path.abspath(config))
    if config in seen:
        return []
    seen.add(config)
    checkout = Path(os.path.abspath(checkout))
    directory = Path(os.path.abspath(directory))
    out: list[str] = []
    for entry in [*(data.get("files") or []), *(data.get("include") or [])]:
        if not isinstance(entry, str):
            return None
        if entry.lower().startswith(_CONFIG_DIR):
            entry = str(directory) + entry[len(_CONFIG_DIR) :]
        fixed, container = _entry_container(entry, config.parent)
        if Path(container).is_relative_to(directory):
            continue
        try:
            rel = Path(container).relative_to(checkout)
        except ValueError:
            continue
        prefix = posix_path(str(rel))
        if prefix == ".":
            prefix = ""
        rest = entry[len(fixed) :]
        if _GLOB_CHARS.search(entry):
            # The directory part above is normalized on its own; the whole glob
            # component follows it, leading dot included, so `shared/.*.ts`
            # keeps its dot instead of rebuilding as `shared*.ts`.
            pattern = posix_path(f"{prefix}/{rest}" if prefix else rest).lstrip("/")
        else:
            pattern = posix_path(prefix).lstrip("/")
        while "//" in pattern:
            pattern = pattern.replace("//", "/")
        if pattern in ("", "."):
            pattern = ""
        tail = re.split(r"[/\\]", entry.rstrip("/" + os.sep + chr(92)))[-1]
        if (
            _GLOB_CHARS.search(entry)
            and pattern not in ("", ".")
            and (
                entry.endswith(("/", os.sep, chr(92)))
                or ("." not in tail and not _GLOB_CHARS.search(tail))
            )
        ):
            # a glob entry ending in a separator, or whose last component is
            # an extensionless, wildcard-free literal (TypeScript's
            # `isImplicitGlob`: no `.`, `*` or `?` in it), names directories:
            # TypeScript (like a plain `src` entry) includes the files under
            # every directory it matches, at any depth — `../shared/*/src`
            # lists `shared/foo/src/a.ts` under `tsc --showConfig`, as does
            # the trailing-slash spelling; a wildcard tail (`../shared/*`,
            # `../shared/*/s*`) names files too and stays a file glob
            pattern = f"{pattern.rstrip('/')}/**/*"
        if pattern not in out:
            out.append(pattern)
    extends = data.get("extends") or []
    for spec in [extends] if isinstance(extends, str) else extends:
        base = _extended_config(config, spec) if isinstance(spec, str) else None
        if base is None:
            return None
        try:
            nested_data = load_tsconfig(base)
        except (OSError, ValueError):
            return None
        nested = _entries_outside_directory(base, directory, checkout, nested_data, seen)
        if nested is None:
            return None
        for entry in nested:
            if entry not in out:
                out.append(entry)
    return out


def _outside_entries(
    config: Path, directory: Path, checkout: Path, seen: set[Path] | None = None
) -> list[str] | None:
    """Checkout-relative `files`/`include` entries of `config` and the configs
    it extends that lie outside `directory`, so a change one of them names can
    be emitted by the project. None when a config cannot be read, so the caller
    cannot tell which files the project emits."""
    seen = set() if seen is None else seen
    config = Path(os.path.abspath(config))
    if config in seen:
        return []
    try:
        data = load_tsconfig(config)
    except (OSError, ValueError):
        return None
    return _entries_outside_directory(config, directory, checkout, data, seen)


def _local_directory_entries(
    checkout: Path, config: Path, known: list[str], changed_paths: list[str] | None = None
) -> list[str]:
    """Checkout-relative entries of a kept project no member owns whose local
    documents the merge keeps: the directory itself, or — when it holds member
    scopes (an ancestor like the packages root a member references with `../`)
    — one entry per child directory that holds no member scope. The ancestor's
    own local files stay unowned outside documents of the member whose merge
    keeps it; a child holding a member scope belongs to that member as a
    whole, so its files keep that owner rather than reading as unowned. Files
    directly in the ancestor's own directory keep the unowned full-set
    fallback: no entry can name them without also naming a member scope.
    `changed_paths` are the delta's paths: a child directory a changed path
    implies under the ancestor is listed too, because HEAD's listing no longer
    names one git removed when its last file was deleted, yet the merge still
    keeps that child's documents."""
    try:
        rel = posix_path(str(config.parent.relative_to(checkout)))
    except ValueError:
        return []
    if any(project_owns(project, rel) for project in known):
        # A member owns this directory as a whole (a root project is inside
        # every member): its files are that member's, never unowned here.
        return []
    held = [project for project in known if project_owns(rel, project)]
    if not held:
        return [rel]
    parent = checkout / rel
    if not parent.is_dir():
        return []
    out: list[str] = []
    for child in sorted(parent.iterdir()):
        if not child.is_dir():
            continue
        entry = posix_path(child.relative_to(checkout).as_posix())
        if any(project_owns(entry, project) for project in held):
            continue
        out.append(entry)
    for path in changed_paths or []:
        path = posix_path(path)
        if not path.startswith(rel + "/"):
            continue
        rest = path[len(rel) + 1 :]
        if "/" not in rest:
            # a file directly in the ancestor's own directory: the full-set
            # fallback, as above — no entry can name it without a member scope
            continue
        entry = f"{rel}/{rest.split('/', 1)[0]}"
        if entry in out or any(project_owns(entry, project) for project in held):
            continue
        out.append(entry)
    return out


def _member_outside_entries(
    checkout: Path,
    member: str,
    known: list[str],
    base_config: tuple[Path, dict[str, Any]] | None = None,
    changed_paths: list[str] | None = None,
) -> list[str] | None:
    """Outside entries of every project `member`'s plan indexes and keeps for
    its merge: its own config and the referenced projects the merge keeps, so
    an outside change a referenced project emits selects the member. A kept
    project no member owns also contributes its directory: its local documents
    are unowned outside documents in `member`'s merged index. `base_config`
    replaces the read of one config (path, parsed BASE content), so a dropped
    reference is still walked. `changed_paths` are the delta's paths, so a
    child directory of a kept ancestor that HEAD no longer lists — git deleted
    its last file — still covers the change."""
    base = Path(os.path.abspath(checkout))
    overrides = {} if base_config is None else {base_config[0]: base_config[1]}
    out: list[str] = []
    walked: set[str] = set()

    def visit(root: str) -> bool:
        if root in walked:
            return True
        walked.add(root)
        config = _indexer_config(base, root)
        override = overrides.get(config)
        if override is not None:
            data: dict[str, Any] | None = override
        elif not config.is_file():
            return True
        else:
            try:
                data = load_tsconfig(config)
            except (OSError, ValueError):
                data = None
        references: list[str] = []
        for entry in (data or {}).get("references") or []:
            rel = _reference_path(entry)
            if rel:
                references.append(os.path.normpath(os.path.join(config.parent, rel)))
        for reference in references:
            if not visit(reference):
                return False
        if data is not None and _declares_no_files(data):
            return True
        if not _merge_can_keep(base, config, member, known):
            return True
        entries = (
            _entries_outside_directory(config, config.parent, base, override)
            if override is not None
            else _outside_entries(config, config.parent, base)
        )
        if entries is None:
            return False
        local = _local_directory_entries(base, config, known, changed_paths)
        for entry in local:
            if entry not in entries:
                entries.append(entry)
        for entry in entries:
            if entry not in out:
                out.append(entry)
        return True

    if not visit(member):
        return None
    return out


def _outside_entries_for_project(checkout: Path, project: str) -> list[str] | None:
    """Outside entries of the tsconfig a project is indexed through. A member
    directory with no `tsconfig.json` is indexed through the generated
    `tsconfig.scip.json`, which includes only its own directory, so it emits
    nothing outside: an empty list. None keeps its meaning — a config that
    exists but cannot be read, so the caller cannot tell what is emitted."""
    config = _indexer_config(checkout, project)
    if config.is_file():
        return _outside_entries(config, config.parent, checkout)
    target = Path(os.path.normpath(os.path.join(checkout, posix_path(project))))
    if target.name == "tsconfig.scip.json":
        # A generated target names its member directory's config; before the
        # harness writes it, that member is indexed through it, so it emits
        # nothing outside its directory either.
        target = target.parent
    return [] if target.is_dir() else None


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
        for root, has_references in _walk_references(checkout, target, set()):
            config = _indexer_config(checkout, root)
            if not _merge_can_keep(checkout, config, target, known):
                continue
            if config not in run_of:
                run_of[config] = len(runs)
                target_of_run = member_of.get(config, root)
                emitter = (
                    target_of_run
                    if config in member_of
                    else _emitting_project(checkout, config, root)
                )
                run = _project_run(checkout, target_of_run, config, has_references)
                # Only a member without references ran alone before: an empty one failed then too.
                runs.append(
                    run._replace(
                        own=config in member_of and not run.drop_references,
                        emitter=emitter,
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


def _project_run(checkout: Path, target: str, config: Path, has_references: bool) -> ProjectRun:
    drop = has_references and config.name != "jsconfig.json" and config.is_relative_to(checkout)
    return ProjectRun(target, config, drop)


def _write_without_references(config: Path) -> Path:
    """Create a config that extends `config`, beside it under a fresh name: a
    file already in the tree is never overwritten, and the harness removes only
    the file created here."""
    fd, name = tempfile.mkstemp(
        prefix=NO_REFERENCES_PREFIX, suffix=f".{config.name}", dir=config.parent
    )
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
            handle.write(json.dumps({"extends": f"./{config.name}"}) + "\n")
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
    reads, whose failure is that member's alone), `("emitter", run, project)` when a
    run's documents enter a merge under another member's reference walk, and
    `("merge", run, member)` in merge order.

    A field is a path — a member directory or a generated config — so the caller writes
    them NUL-terminated: a tab or a newline in a directory's name is a byte of the path,
    not a field break, and a tab-separated plan cut `packages/li<TAB>b` at the tab."""
    checkout = Path(os.path.abspath(checkout))
    runs, merge = plan_project_runs(checkout, targets, known)
    records: list[tuple[str, ...]] = []
    index: list[tuple[str, ...]] = []
    written: list[Path] = []
    try:
        for i, run in enumerate(runs):
            target = run.target
            if run.drop_references:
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
        if any(member != run.emitter for pair_run, member in merge if pair_run == i):
            records.append(("emitter", str(i), run.emitter))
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
    base_configs: dict[str, dict] | None = None,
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


def _base_config(checkout: Path, base_rev: str, relpath: str) -> dict | None:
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


def _outside_entry_prefix(pattern: str) -> str:
    glob = _GLOB_CHARS.search(pattern)
    return pattern if glob is None else pattern[: glob.start()]


def _outside_entries_overlap(first: str, second: str) -> bool:
    """Whether two outside include entries may name a common file. Compared by
    their fixed prefixes: a shared prefix can overlap (a false positive only
    adds a member), disjoint prefixes cannot."""
    a = _outside_entry_prefix(first)
    b = _outside_entry_prefix(second)
    return not a or not b or a.startswith(b) or b.startswith(a)


def _expand_competing_emitters(
    projects: list[str],
    selected: list[str],
    outside: dict[str, list[str] | None],
) -> list[str]:
    """Include members whose outside includes can emit a file a selected member
    emits: a whole selected index is converted on a config rebuild, so a
    competing emitter left out could overwrite the preferred copy."""
    chosen = set(selected)
    grew = True
    while grew:
        grew = False
        selected_entries: list[str] = []
        unbounded = False
        for project in chosen:
            entries = outside[project]
            if entries is None:
                unbounded = True
            else:
                selected_entries.extend(entries)
        for project in projects:
            if project in chosen:
                continue
            entries = outside[project]
            if entries == []:
                continue
            if entries is None:
                competes = unbounded or bool(selected_entries)
            else:
                competes = unbounded or any(
                    _outside_entries_overlap(a, b) for a in selected_entries for b in entries
                )
            if competes:
                chosen.add(project)
                grew = True
    return [project for project in projects if project in chosen]


def select_projects_for_delta(
    projects: list[str],
    changed_paths: list[str],
    base_configs: dict[str, dict] | None = None,
    expanded: set[str] | None = None,
    checkout: Path | None = None,
) -> list[str]:
    """Select every member for shared changes and configs that discovery
    expanded at HEAD or BASE. A member can also emit files outside its own
    directory through files, include or extends. Select it for changes under
    those prefixes, or for any TypeScript change if its config is unreadable.
    An unowned TypeScript path keeps the full set in a mixed window and
    selects nothing on its own.

    A non-TypeScript, non-config change inside a member (a README, for
    example) does not select that member.
    """
    if not projects:
        return []
    if any(is_shared_change(path) for path in changed_paths) or any(
        _walked_config_change(projects, path, base_configs, expanded) for path in changed_paths
    ):
        return list(projects)
    outside: dict[str, list[str] | None] | None = None
    base: Path | None = None
    if checkout is not None:
        base = Path(os.path.abspath(checkout))
        outside = {
            project: _member_outside_entries(base, project, projects, None, changed_paths)
            for project in projects
        }
    if outside is not None and base is not None and base_configs:
        for relpath, base_data in base_configs.items():
            path = posix_path(relpath)
            project = next((p for p in projects if path == _member_stop_config(p)), None)
            if project is None:
                continue
            config = _indexer_config(base, project)
            previous = _member_outside_entries(
                base, project, projects, (config, base_data), changed_paths
            )
            current = outside[project]
            if previous is None or any(entry not in (current or []) for entry in previous):
                # A config that drops outside coverage can retire a document a
                # competing emitter used to lose; only the full set rebuilds it.
                return list(projects)

    def covers_outside(project: str, path: str) -> bool:
        if outside is None:
            return False
        entries = outside[project]
        if entries is None:
            return is_index_trigger(path)
        return any(_entry_matches(path, entry) for entry in entries)

    selected = [
        project
        for project in projects
        if any(
            (project_owns(project, path) and is_index_trigger(path))
            or (is_index_trigger(path) and covers_outside(project, path))
            # a member named by a config file: its own change is its own,
            # whatever the file is named — discovery made it a member
            or posix_path(path) == _member_stop_config(project)
            for path in changed_paths
        )
    ]
    if (
        outside is not None
        and selected
        and any(is_member_config_change(path, projects) for path in changed_paths)
    ):
        selected = _expand_competing_emitters(projects, selected, outside)
    unowned_ts = [
        path
        for path in changed_paths
        if is_typescript_path(path)
        and not any(
            project_owns(project, path) or covers_outside(project, path) for project in projects
        )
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
    filt.add_argument(
        "--checkout", type=Path, help="checkout for member configs and their BASE revisions"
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
        expanded = expanded_config_paths(args.checkout) if args.checkout else None
        base_configs: dict[str, dict] | None = None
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
                    name.endswith(".json") and (path in stop_configs or path in expanded)
                ):
                    parsed = _base_config(args.checkout, args.base_rev, path)
                    if parsed is not None:
                        base_configs[path] = parsed
        projects = select_projects_for_delta(
            list(args.projects),
            changed,
            base_configs,
            expanded,
            checkout=args.checkout or Path.cwd(),
        )
    # One NUL-terminated path per record: a member directory is a path, so a space, a
    # tab or a newline in it is a byte of the name, not a record break. The shell loads
    # the list with `mapfile -t -d ''`.
    for project in projects:
        sys.stdout.buffer.write(os.fsencode(project) + b"\0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
