#!/usr/bin/env python3
"""Merge SCIP Index files into one index.

Each input is a complete Index (scip-typescript --output). Documents and
external symbols are concatenated; metadata is taken from the first non-empty
input. An all-empty input list, or only empty files, writes a zero-byte
output so the converter treats it as an empty index.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_VENDOR = Path(__file__).resolve().parent / "vendor"


def _ensure_scip_pb2():
    if str(_VENDOR) not in sys.path:
        sys.path.insert(0, str(_VENDOR))
    try:
        import scip_pb2
    except Exception as e:  # ImportError, or protobuf VersionError
        raise SystemExit(
            f"cannot load vendor/scip_pb2.py ({e}): merging indexes needs protobuf>=7.35.1"
        ) from e
    return scip_pb2


def merge_indexes(paths: list[Path], output: Path) -> None:
    scip_pb2 = _ensure_scip_pb2()
    merged = scip_pb2.Index()
    has_payload = False
    for path in paths:
        data = path.read_bytes() if path.is_file() else b""
        if not data:
            continue
        idx = scip_pb2.Index()
        idx.ParseFromString(data)
        if not has_payload and idx.HasField("metadata"):
            merged.metadata.CopyFrom(idx.metadata)
        merged.documents.extend(idx.documents)
        merged.external_symbols.extend(idx.external_symbols)
        has_payload = True
    if not has_payload:
        output.write_bytes(b"")
        return
    output.write_bytes(merged.SerializeToString())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("indexes", nargs="+", type=Path)
    args = parser.parse_args(argv)
    merge_indexes(args.indexes, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
