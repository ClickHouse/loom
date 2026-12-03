#!/usr/bin/env python3
"""Discover and narrow TypeScript projects for scip-typescript.

An umbrella (solution-style) root tsconfig — one that only references other
projects, typically with `"files": []` — cannot be indexed as a single
workspace: scip-typescript loads every referenced project at once and can
exhaust the heap. This helper expands that root to its member project
directories or explicit tsconfig files, and on a delta pass keeps only the
members that contain a changed path. A change to a shared config or lockfile
falls back to the full member set, and so does a TypeScript path that no
member owns when the window also selects a member or changes a manifest or
lockfile. A window whose only changes are such paths selects none: the merge
keeps a document only from a member that owns it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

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


def discover_umbrella_projects(checkout: Path, tsconfig: Path | None = None) -> list[str]:
    """Member project directories or explicit tsconfig paths of an umbrella
    root, or an empty list if the root tsconfig is a regular project."""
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
    return _expand_references(checkout, root, data, seen=set())


def _expand_references(checkout: Path, tsconfig: Path, data: dict, seen: set[Path]) -> list[str]:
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
                out.extend(_expand_references(checkout, member_tsconfig, member, seen))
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


def is_index_trigger(relpath: str) -> bool:
    """A path that should select its owning member for (re)indexing."""
    return is_typescript_path(relpath) or is_project_config_change(relpath)


def select_projects_for_delta(projects: list[str], changed_paths: list[str]) -> list[str]:
    """Projects to index for this window. Shared config/lockfile changes keep
    the full set. A TypeScript path that no named project owns keeps the full
    set when the window also selects a project or changes a manifest or
    lockfile, and selects none when the window holds nothing else: the merge
    would drop it from every member's index.

    A non-TypeScript, non-config change inside a member (a README, for
    example) does not select that member.
    """
    if not projects:
        return []
    if any(is_shared_change(path) for path in changed_paths):
        return list(projects)
    keys = {project: _key(project) for project in projects}
    selected = [
        project
        for project in projects
        if any(
            project_owns(keys[project], path) and is_index_trigger(path) for path in changed_paths
        )
    ]
    unowned_ts = [
        path
        for path in changed_paths
        if is_typescript_path(path)
        and not any(project_owns(keys[project], path) for project in projects)
    ]
    if unowned_ts and (selected or any(is_project_config_change(path) for path in changed_paths)):
        # The converter reads definition kinds from the members it is given, so a
        # narrower set would write fewer `calls` edges for the owned files than the
        # full set does; an unowned manifest rebuilds every member, as before.
        return list(projects)
    return selected


def _key(path: str) -> str:
    """A path as the store keys it: its bytes decoded as UTF-8 with `replace`, which is
    what `scip_to_delta.py` keys a document by. A valid name is unchanged; a member
    directory whose own name is not UTF-8 still matches the list entry for its files."""
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _read_lines(path: Path | None) -> list[str]:
    """A `git_paths` list: NUL-separated names, each decoded as UTF-8 with `replace`
    (the delta's one key), so a window entry names the document the store holds. A name
    may hold a newline, so the list is split on NUL only and nothing is stripped."""
    if path is None or not path.is_file():
        return []
    return [name.decode("utf-8", "replace") for name in path.read_bytes().split(b"\0") if name]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    discover = sub.add_parser("discover", help="print umbrella member directories")
    discover.add_argument("checkout", type=Path)

    filt = sub.add_parser("filter", help="narrow projects to the delta's changed paths")
    filt.add_argument("--changed-file-list", type=Path)
    filt.add_argument("--deleted-file-list", type=Path)
    filt.add_argument("projects", nargs="*")

    shared = sub.add_parser(
        "has-shared",
        help="exit 0 if the window contains a shared config or lockfile",
    )
    shared.add_argument("--changed-file-list", type=Path)
    shared.add_argument("--deleted-file-list", type=Path)

    config = sub.add_parser(
        "has-config",
        help="exit 0 if the window contains a package manifest, lockfile, or tsconfig",
    )
    config.add_argument("--changed-file-list", type=Path)
    config.add_argument("--deleted-file-list", type=Path)

    args = parser.parse_args(argv)
    if args.cmd == "discover":
        projects = discover_umbrella_projects(args.checkout)
    elif args.cmd == "has-shared":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        return 0 if any(is_shared_change(path) for path in changed) else 1
    elif args.cmd == "has-config":
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        return 0 if any(is_project_config_change(path) for path in changed) else 1
    else:
        changed = _read_lines(args.changed_file_list) + _read_lines(args.deleted_file_list)
        projects = select_projects_for_delta(list(args.projects), changed)
    # One path per line so a member whose path contains a space is not split
    # by the shell when it loads the list.
    for project in projects:
        sys.stdout.buffer.write(os.fsencode(project) + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
