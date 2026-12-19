#!/usr/bin/env python3
"""Merge SCIP Index files into one index.

Each input is a complete Index (scip-typescript --output). Documents are
keyed by relative_path so a file emitted by more than one isolated run
appears once. When a compiler tree was read (the production path), a
document is kept from a part iff the part's emitter — `--emitter`, defaulting
to its `--project`, normalised to a project identity — equals `owner(file)`
from the ownership function: the selected/known member projects plus the
transitive `projectReferences` closure of their configs, preferring an
error-free holder (scip-typescript refuses a config with a non-TS18003
diagnostic and indexes nothing), then an in-scope holder, with symlinked spellings
grouped by canonical path. A part whose emitter is not the owner is dropped.
A document no candidate project holds is kept from the emitting project first
by path, independent of merge order, so a delta and a full pass keep the same
copy. The emitting project is kept separate from the member whose reference
walk followed it (`--emitter`): a referenced project's part enters the merge
under the member's `--project`, but its documents still carry the emitting
project's name. `--known-project` carries the full member set to a partial
merge so it computes the same owner map as a full pass.

Only in the no-oracle fallback (no tree was read) does ownership fall back to
the directory-scope model: the longest matching project scope owns a document,
and sibling tsconfigs in the same directory share a scope, so each keeps the
documents it emitted and a path present in more than one of those indexes
keeps the last copy. Metadata is taken from the first non-empty input, every
metadata record in it, as the parser merges them. External symbols are deduped
on the raw payload, keyed the way documents are keyed by relative_path: every
member's part names the same external package, and the merged index keeps one
copy of each. An all-empty input list, or only empty files, writes a zero-byte
output so the converter treats it as an empty index.

The merge reads only the top-level records and each document's
relative_path, and copies the records it keeps byte for byte. Documents
are told apart by the raw path bytes, and ownership compares those bytes:
the member's own name arrives as argv text, which Python decodes with
`surrogateescape`, and a document's raw bytes decode to the same spelling
under `surrogateescape`, so a member whose directory is not UTF-8 owns its
documents and two directories that differ by one undecodable byte stay two
owners. The paths it returns as kept are those raw bytes, and `owned_by` compares a
candidate by its raw bytes, so a path no part indexed stays failed even when another
path decodes to the same replacement text. A document python-protobuf would refuse (a string field
that is not UTF-8) reaches the converter, which decides what to do with it. A
record, fixed-width value, varint, tag or group that the protobuf parser would
refuse is corrupt: the merge stops and names the part, as the whole-index parse
used to.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

_HARNESS = Path(__file__).resolve().parent


def _load_harness_module(name: str) -> Any:
    path = _HARNESS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_ts_projects = _load_harness_module("scip_ts_projects")
project_owns = _ts_projects.project_owns
project_scope = _ts_projects.project_scope
posix_path = _ts_projects.posix_path
scope_specificity = _ts_projects.scope_specificity
member_emits_outside = _ts_projects.member_emits_outside
_converter = _load_harness_module("scip_to_delta")
_read_index = _converter._read_index
_top_level_records = _converter._top_level_records
_document_path_bytes = _converter._document_path_bytes

_METADATA, _DOCUMENT, _EXTERNAL_SYMBOL = 1, 2, 3


def _preferred_owners(
    projects: list[str], relpath: str, membership: dict[str, list[str]] | None = None
) -> list[str]:
    """The owners of `relpath` with the longest scope: one member, or sibling
    explicit tsconfigs that share a directory. With the oracle's parsed
    membership, a project whose residual member holds the file owns it even
    when a deeper child's directory scope would otherwise claim it."""
    owners = [project for project in projects if project_owns(project, relpath)]
    if not owners:
        return []
    if membership:
        holders = [project for project in owners if relpath in membership.get(project, ())]
        if holders:
            owners = holders
    best_scope = max(scope_specificity(project) for project in owners)
    return [project for project in owners if scope_specificity(project) == best_scope]


def _preferred_owner(
    projects: list[str], relpath: str, membership: dict[str, list[str]] | None = None
) -> str | None:
    tied = _preferred_owners(projects, relpath, membership)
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
    kept: set[bytes] | frozenset[bytes] = frozenset(),
    checkout: Path | None = None,
    tree: Any = None,
) -> list[str]:
    """The paths a member whose indexer failed would have given the merge:
    a path whose owner is one of `members` and no part kept its document
    (`kept`, the raw paths `merge_indexes` returns). With the oracle's tree,
    ownership is the parsed fileNames' owner; without it, the directory scope
    is the conservative fallback."""
    failed = {_member_id(member) for member in members}
    if checkout is not None and tree is not None and not tree.fallback:
        owner_map = _ts_projects.ownership_of(tree, checkout, known_projects) or {}
        failed_ids = {_ts_projects.project_identity(member, checkout) for member in members}
        emitted: set[str] = set()
        for member in members:
            if _member_id(member) not in failed:
                continue
            for config in _ts_projects._closure_configs(tree, member, checkout):
                entry = tree.entry(config)
                if entry is not None and entry["parsed"]:
                    emitted.update(entry["fileNames"])
        # The Git candidate list holds tracked paths only; a symlinked
        # directory emits a spelling the commit does not hold, and that
        # document is the failed member's to keep as much as its real path.
        for name in sorted(emitted):
            if posix_path(name) not in {posix_path(path) for path in paths}:
                paths = [*paths, name]
        out = []
        for path in paths:
            if path.encode("utf-8", "surrogateescape") in kept:
                continue
            owner = owner_map.get(posix_path(path))
            if owner is not None:
                if owner in failed_ids:
                    out.append(path)
                continue
            if any(
                member_emits_outside(tree, checkout, member, path)
                for member in members
                if _member_id(member) in failed
            ):
                out.append(path)
        return out
    membership = None
    if checkout is not None and tree is not None and not tree.fallback:
        membership = _ts_projects._membership(tree, known_projects, checkout)
    out = []
    for path in paths:
        if path.encode("utf-8", "surrogateescape") in kept:
            continue
        owners = _preferred_owners(known_projects, path, membership)
        if any(_member_id(owner) in failed for owner in owners):
            out.append(path)
        elif (
            not owners
            and checkout is not None
            and tree is not None
            and any(
                member_emits_outside(tree, checkout, member, path)
                for member in members
                if _member_id(member) in failed
            )
        ):
            out.append(path)
    return out


def _keeps(
    project: str, relpath: str, owners: list[str], membership: dict[str, list[str]] | None = None
) -> bool:
    # Keep documents this member owns. Documents followed through
    # TypeScript project references into another package are
    # dropped even when that package is not in this merge, so a
    # subset rebuild cannot overwrite the other package's rows.
    # owners is the full discovered set: a root-level tsconfig owns
    # every path, so ownership still prefers a longer member that
    # was not indexed in this run.
    if not project_owns(project, relpath):
        return False
    owner = _preferred_owner(owners, relpath, membership)
    # Compare scopes, not raw project strings: a generated member
    # target is dir/tsconfig.scip.json, while --known-project still
    # names dir.
    return owner is None or project_scope(owner) == project_scope(project)


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _write_record(out: BinaryIO, field: int, payload: Any) -> None:
    out.write(_encode_varint(field << 3 | 2))  # wire type 2, length-delimited
    out.write(_encode_varint(len(payload)))
    out.write(payload)


def merge_indexes(
    paths: list[Path],
    output: Path,
    projects: list[str] | None = None,
    known_projects: list[str] | None = None,
    emitters: list[str] | None = None,
    checkout: Path | None = None,
    membership: dict[str, list[str]] | None = None,
    tree: Any = None,
) -> set[bytes]:
    """Write the merged index; return the raw paths whose document it holds."""
    if projects is not None and len(projects) != len(paths):
        raise SystemExit("--project count must match the number of indexes")
    if emitters is not None and len(emitters) != len(paths):
        raise SystemExit("--emitter count must match the number of indexes")
    owners = list(known_projects if known_projects is not None else (projects or []))
    if tree is None and checkout is not None:
        tree = _ts_projects.load_tree(checkout)
    owner_map = None
    if tree is not None and not tree.fallback and checkout is not None:
        owner_map = _ts_projects.ownership_of(tree, checkout, owners)
    effective_membership = membership
    if (
        effective_membership is None
        and owner_map is None
        and checkout is not None
        and tree is not None
    ):
        if not tree.fallback:
            effective_membership = _ts_projects._membership(tree, owners, checkout)
    metadata: list[Any] = []
    documents: dict[bytes, Any] = {}
    outside_members: dict[bytes, str] = {}
    external_symbols: dict[bytes, Any] = {}
    has_payload = False
    for i, path in enumerate(paths):
        data = _read_index(str(path)) if path.is_file() else b""
        if not data:
            continue
        project = projects[i] if projects is not None else None
        emitter = emitters[i] if emitters is not None else project
        try:
            for field, payload in _top_level_records(data):
                if field == _METADATA and not has_payload:
                    metadata.append(payload)
                elif field == _DOCUMENT:
                    raw = _document_path_bytes(payload)
                    rel = raw.decode("utf-8", "surrogateescape")
                    if project is None:
                        documents[raw] = payload
                    elif owner_map is not None:
                        owner = owner_map.get(rel)
                        emitter_id = (
                            _ts_projects.project_identity(emitter, checkout)
                            if emitter is not None
                            else _ts_projects.project_identity(project, checkout)
                        )
                        if owner is not None:
                            if emitter_id == owner:
                                documents[raw] = payload
                        else:
                            # No parsed project holds the path: keep the copy
                            # from the first emitting project by path, so a
                            # delta and a full pass keep the same document.
                            member = posix_path(emitter if emitter is not None else project)
                            chosen = outside_members.get(raw)
                            if chosen is None or member < chosen:
                                outside_members[raw] = member
                                documents[raw] = payload
                    elif _preferred_owners(owners, rel, effective_membership):
                        if _keeps(project, rel, owners, effective_membership):
                            documents[raw] = payload
                    else:
                        member = posix_path(emitter if emitter is not None else project)
                        chosen = outside_members.get(raw)
                        if chosen is None or member < chosen:
                            outside_members[raw] = member
                            documents[raw] = payload
                elif field == _EXTERNAL_SYMBOL:
                    external_symbols.setdefault(bytes(payload), payload)
        except ValueError as e:
            raise SystemExit(f"{path}: corrupt part: {e}") from e
        has_payload = True
    # The parts stay mapped while the output is written, so write beside the
    # output and swap it in; truncating an input that is also the output would
    # pull the mapped pages away. The temporary is created exclusively under a
    # fresh name, so it can never be one of the inputs.
    fd, tmp_name = tempfile.mkstemp(dir=output.parent, prefix=output.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            if has_payload:
                for payload in metadata:
                    _write_record(out, _METADATA, payload)
                for payload in documents.values():
                    _write_record(out, _DOCUMENT, payload)
                for payload in external_symbols.values():
                    _write_record(out, _EXTERNAL_SYMBOL, payload)
        os.replace(tmp, output)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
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
        "--emitter",
        action="append",
        default=[],
        help="project that emitted the corresponding index (same order); the "
        "outside-document tie-break uses it instead of --project",
    )
    parser.add_argument(
        "--failed-project",
        action="append",
        default=[],
        help="a member whose indexer failed; with --paths, the paths it owns are "
        "written to --failed-paths",
    )
    parser.add_argument(
        "--checkout",
        type=Path,
        help="checkout root, so a failed member's outside files are marked failed",
    )
    parser.add_argument("--tree", type=Path, help="persisted oracle tree of the pass")
    parser.add_argument(
        "--paths", type=Path, help="candidate paths, NUL-separated (`git ls-files -z`)"
    )
    parser.add_argument("--failed-paths", type=Path, help="where the failed members' paths go")
    parser.add_argument("indexes", nargs="+", type=Path)
    args = parser.parse_args(argv)
    projects = args.project or None
    known = args.known_project or None
    emitters = args.emitter or None
    if args.checkout is not None:
        tree = _ts_projects.load_or_build_tree(args.checkout, args.tree)
    else:
        tree = _ts_projects.read_tree_file(args.tree) if args.tree is not None else None
    kept = merge_indexes(
        args.indexes,
        args.output,
        projects,
        known,
        emitters,
        checkout=args.checkout,
        tree=tree,
    )
    if args.failed_paths is not None:
        # git prints a name that is not UTF-8 as its raw bytes. The candidate list is
        # NUL-separated (`git ls-files -z`): a name holding a tab or a newline rides it
        # as the one path it is, where a line list carries a C-quoted line that names
        # nothing and the file would lose its skip record.
        text = args.paths.read_bytes().decode("utf-8", "surrogateescape") if args.paths else ""
        candidates = [part for part in text.split("\0") if part]
        checked_tree = tree or _ts_projects._Tree(configs={}, fallback="no checkout")
        failed = owned_by(
            candidates,
            args.failed_project,
            known or args.failed_project,
            kept,
            args.checkout,
            checked_tree,
        )
        # NUL-separated too: the converter reads it as the same raw bytes.
        args.failed_paths.write_bytes(
            b"".join(f"{path}\0".encode("utf-8", "surrogateescape") for path in failed)
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
