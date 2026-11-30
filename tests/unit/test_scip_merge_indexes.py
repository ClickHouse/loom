"""Merge isolated scip-typescript Index files into one index."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "scip_merge_indexes.py"
)
_SPEC = importlib.util.spec_from_file_location("scip_merge_indexes", _SCRIPT)
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def _index_with_docs(relative_paths: list[str]) -> bytes:
    scip_pb2 = _MOD._ensure_scip_pb2()
    idx = scip_pb2.Index()
    idx.metadata.project_root = "file:///repo"
    for path in relative_paths:
        doc = idx.documents.add()
        doc.relative_path = path
    return idx.SerializeToString()


def test_merge_concatenates_documents_and_skips_empty_parts(tmp_path: Path) -> None:
    a = tmp_path / "a.scip"
    b = tmp_path / "b.scip"
    empty = tmp_path / "empty.scip"
    a.write_bytes(_index_with_docs(["packages/app/src/a.ts"]))
    b.write_bytes(_index_with_docs(["packages/lib/src/b.ts"]))
    empty.write_bytes(b"")
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([a, empty, b], out)
    scip_pb2 = _MOD._ensure_scip_pb2()
    merged = scip_pb2.Index()
    merged.ParseFromString(out.read_bytes())
    assert merged.metadata.project_root == "file:///repo"
    assert [d.relative_path for d in merged.documents] == [
        "packages/app/src/a.ts",
        "packages/lib/src/b.ts",
    ]


def test_merge_of_only_empty_files_is_zero_bytes(tmp_path: Path) -> None:
    empty = tmp_path / "empty.scip"
    empty.write_bytes(b"")
    out = tmp_path / "merged.scip"
    _MOD.merge_indexes([empty], out)
    assert out.read_bytes() == b""
