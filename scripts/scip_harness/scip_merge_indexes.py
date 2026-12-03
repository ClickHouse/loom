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
the first non-empty input, every metadata record in it, as the parser
merges them. External
symbols are concatenated. An all-empty input list, or only empty files,
writes a zero-byte output so the converter treats it as an empty index.

The merge reads only the top-level records and each document's
relative_path, and copies the records it keeps byte for byte. Documents
are told apart by the raw path bytes; the path is decoded only to ask which
project owns it, and the member's own name is decoded the same way
(`owner_key`, `replace`) so a member whose directory is not UTF-8 owns its
documents. A document python-protobuf would refuse (a string field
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
scope_specificity = _ts_projects.scope_specificity
owner_key = _ts_projects.owner_key
_converter = _load_harness_module("scip_to_delta")
_read_index = _converter._read_index
_top_level_records = _converter._top_level_records
_document_path_bytes = _converter._document_path_bytes

_METADATA, _DOCUMENT, _EXTERNAL_SYMBOL = 1, 2, 3


def _preferred_owner(projects: list[str], relpath: str) -> str | None:
    owners = [project for project in projects if project_owns(project, relpath)]
    if not owners:
        return None
    best_scope = max(scope_specificity(project) for project in owners)
    tied = [project for project in owners if scope_specificity(project) == best_scope]
    # Sibling explicit tsconfigs share a directory scope. Returning one of
    # them still lets each sibling keep its documents (scopes match) while
    # a shorter ancestor, such as a root tsconfig, is dropped.
    return tied[0]


def _keeps(project: str, relpath: str, owners: list[str]) -> bool:
    # Keep documents this member owns. Documents followed through
    # TypeScript project references into another package are
    # dropped even when that package is not in this merge, so a
    # subset rebuild cannot overwrite the other package's rows.
    # owners is the full discovered set: a root-level tsconfig owns
    # every path, so ownership still prefers a longer member that
    # was not indexed in this run.
    if not project_owns(project, relpath):
        return False
    owner = _preferred_owner(owners, relpath)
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
) -> set[str]:
    """Write the merged index; return the paths whose document it holds, as text."""
    if projects is not None and len(projects) != len(paths):
        raise SystemExit("--project count must match the number of indexes")
    # The plan names a member as argv text, where a directory whose name is not UTF-8
    # arrives surrogate-escaped; a document's path is the `replace` decoding of its raw
    # bytes. Ownership compares the two, so both sides are the one key (`owner_key`).
    owner_source = known_projects if known_projects is not None else (projects or [])
    owners = [owner_key(project) for project in owner_source]
    metadata: list[Any] = []
    documents: dict[bytes, Any] = {}
    external_symbols: list[Any] = []
    has_payload = False
    for i, path in enumerate(paths):
        data = _read_index(str(path)) if path.is_file() else b""
        if not data:
            continue
        project = owner_key(projects[i]) if projects is not None else None
        try:
            for field, payload in _top_level_records(data):
                if field == _METADATA and not has_payload:
                    metadata.append(payload)
                elif field == _DOCUMENT:
                    # Key on the raw bytes: two names that differ only by a
                    # malformed byte and a literal U+FFFD decode alike but are
                    # two documents. Ownership reads the decoded text.
                    raw = _document_path_bytes(payload)
                    rel = raw.decode("utf-8", "replace")
                    if project is None or _keeps(project, rel, owners):
                        documents[raw] = payload
                elif field == _EXTERNAL_SYMBOL:
                    external_symbols.append(payload)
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
                for payload in external_symbols:
                    _write_record(out, _EXTERNAL_SYMBOL, payload)
        os.replace(tmp, output)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {raw.decode("utf-8", "replace") for raw in documents}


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
    parser.add_argument("indexes", nargs="+", type=Path)
    args = parser.parse_args(argv)
    projects = args.project or None
    known = args.known_project or None
    merge_indexes(args.indexes, args.output, projects, known)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
