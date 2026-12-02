#!/usr/bin/env python3
"""Merge SCIP Index files into one index.

Each input is a complete Index (scip-typescript --output). Documents are
keyed by relative_path so a file emitted by more than one isolated run
appears once. When --project is given for each input, a document is taken
from the member that uniquely owns it (the longest matching project
scope); that drops copies a dependent emitted by following TypeScript
project references. Sibling tsconfigs in the same directory share a
scope, so each keeps the documents it emitted and a path present in more
than one of those indexes keeps the last copy. Metadata is taken from
the first non-empty input. External
symbols are concatenated. An all-empty input list, or only empty files,
writes a zero-byte output so the converter treats it as an empty index.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path
from typing import Any

_HARNESS = Path(__file__).resolve().parent
_VENDOR = _HARNESS / "vendor"


def _load_ts_projects() -> Any:
    spec = importlib.util.spec_from_file_location(
        "scip_ts_projects", _HARNESS / "scip_ts_projects.py"
    )
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {_HARNESS / 'scip_ts_projects.py'}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ts_projects = _load_ts_projects()
project_owns = _ts_projects.project_owns
project_scope = _ts_projects.project_scope
posix_path = _ts_projects.posix_path


def _ensure_scip_pb2() -> Any:
    if str(_VENDOR) not in sys.path:
        sys.path.insert(0, str(_VENDOR))
    try:
        import scip_pb2
    except Exception as e:  # ImportError, or protobuf VersionError
        raise SystemExit(
            f"cannot load vendor/scip_pb2.py ({e}): merging indexes needs protobuf>=7.35.1"
        ) from e
    return scip_pb2


def _scope_specificity(project: str) -> int:
    """Longer directory scopes win. The root scope '.' has length 1, which
    would otherwise tie a one-character member directory such as 'a'."""
    scope = project_scope(project)
    if scope in (".", ""):
        return 0
    return len(scope)


def _preferred_owners(projects: list[str], relpath: str) -> list[str]:
    """The owners of `relpath` with the longest scope: one member, or sibling
    explicit tsconfigs that share a directory."""
    owners = [project for project in projects if project_owns(project, relpath)]
    if not owners:
        return []
    best_scope = max(_scope_specificity(project) for project in owners)
    return [project for project in owners if _scope_specificity(project) == best_scope]


def _preferred_owner(projects: list[str], relpath: str) -> str | None:
    tied = _preferred_owners(projects, relpath)
    # Sibling explicit tsconfigs share a directory scope. Returning one of
    # them still lets each sibling keep its documents (scopes match) while
    # a shorter ancestor, such as a root tsconfig, is dropped.
    return tied[0] if tied else None


def _member_id(project: str) -> str:
    """A member as --known-project names it: the harness indexes a directory
    without a tsconfig through a generated dir/tsconfig.scip.json."""
    path = posix_path(project).rstrip("/")
    if path == "tsconfig.scip.json" or path.endswith("/tsconfig.scip.json"):
        return str(project_scope(path))
    return path or "."


def owned_by(
    paths: list[str],
    members: list[str],
    known_projects: list[str],
    kept: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """The paths a member whose indexer failed would have given the merge: one of
    `members` is among the path's preferred owners and no part kept its document
    (`kept`, from `merge_indexes`). Sibling tsconfigs share a scope, so a sibling
    that indexed a file stands in for one that failed; the rest of the failed
    sibling's files stay failed."""
    failed = {_member_id(member) for member in members}
    out = []
    for path in paths:
        if path in kept:
            continue
        owners = _preferred_owners(known_projects, path)
        if any(_member_id(owner) in failed for owner in owners):
            out.append(path)
    return out


def merge_indexes(
    paths: list[Path],
    output: Path,
    projects: list[str] | None = None,
    known_projects: list[str] | None = None,
) -> set[str]:
    """Write the merged index; return the paths whose document it holds."""
    if projects is not None and len(projects) != len(paths):
        raise SystemExit("--project count must match the number of indexes")
    scip_pb2 = _ensure_scip_pb2()
    merged = scip_pb2.Index()
    documents: dict[str, object] = {}
    has_payload = False
    for i, path in enumerate(paths):
        data = path.read_bytes() if path.is_file() else b""
        if not data:
            continue
        idx = scip_pb2.Index()
        idx.ParseFromString(data)
        if not has_payload and idx.HasField("metadata"):
            merged.metadata.CopyFrom(idx.metadata)
        project = projects[i] if projects is not None else None
        for doc in idx.documents:
            rel = doc.relative_path
            if projects is not None and project is not None:
                # Keep documents this member owns. Documents followed through
                # TypeScript project references into another package are
                # dropped even when that package is not in this merge, so a
                # subset rebuild cannot overwrite the other package's rows.
                # known_projects is the full discovered set: a root-level
                # tsconfig owns every path, so ownership still prefers a
                # longer member that was not indexed in this run.
                if not project_owns(project, rel):
                    continue
                owners = known_projects if known_projects is not None else projects
                owner = _preferred_owner(owners, rel)
                # Compare scopes, not raw project strings: a generated
                # member target is dir/tsconfig.scip.json, while
                # --known-project still names dir.
                if owner is not None and project_scope(owner) != project_scope(project):
                    continue
            copied = scip_pb2.Document()
            copied.CopyFrom(doc)
            documents[rel] = copied
        merged.external_symbols.extend(idx.external_symbols)
        has_payload = True
    if not has_payload:
        output.write_bytes(b"")
        return set()
    for doc in documents.values():
        merged.documents.append(doc)
    output.write_bytes(merged.SerializeToString())
    return set(documents)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--project",
        action="append",
        default=[],
        help="member path for the corresponding index (same order); "
        "documents are kept from the owning member",
    )
    parser.add_argument(
        "--known-project",
        action="append",
        default=[],
        help="full discovered member set used for ownership; a document is "
        "dropped when a more specific member owns it, even if that member "
        "was not indexed in this run",
    )
    parser.add_argument(
        "--failed-project",
        action="append",
        default=[],
        help="a member whose indexer failed; with --paths, the paths it owns are "
        "written to --failed-paths",
    )
    parser.add_argument("--paths", type=Path, help="newline list of candidate paths")
    parser.add_argument("--failed-paths", type=Path, help="where the failed members' paths go")
    parser.add_argument("indexes", nargs="+", type=Path)
    args = parser.parse_args(argv)
    projects = args.project or None
    known = args.known_project or None
    kept = merge_indexes(args.indexes, args.output, projects, known)
    if args.failed_paths is not None:
        # git prints a name that is not UTF-8 as its raw bytes
        text = (
            args.paths.read_text(encoding="utf-8", errors="surrogateescape") if args.paths else ""
        )
        lines = text.splitlines()
        candidates = [line for line in lines if line]
        failed = owned_by(candidates, args.failed_project, known or args.failed_project, kept)
        args.failed_paths.write_text(
            "".join(f"{path}\n" for path in failed), encoding="utf-8", errors="surrogateescape"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
