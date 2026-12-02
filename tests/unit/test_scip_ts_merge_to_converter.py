"""A TypeScript member index with a document the protobuf parser refuses goes through
the member merge and then the converter: the merge copies the document, the converter
skips it and lists it, and the rest of the run converts (run_typescript_delta.sh runs
the two in this order for a member that indexed)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from tests.unit.test_scip_to_delta_skip import _MARK, _converter, _ts_index_with_undecodable_b

_MERGE = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness" / "scip_merge_indexes.py"


def _merge_module():
    spec = importlib.util.spec_from_file_location("scip_merge_indexes_to_converter", _MERGE)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_document_the_parser_refuses_survives_the_member_merge_and_is_skipped_by_the_converter(
    tmp_path: Path,
) -> None:
    """pkg/b's document holds one string that is not UTF-8. The merge keeps it, so the
    converter can skip it by name and keep the rows of pkg/a/a.ts, which calls into it;
    a merge that parsed the part would raise `DecodeError` before the converter ran."""
    part, root = _ts_index_with_undecodable_b(tmp_path)
    merged = tmp_path / "merged.scip"
    _merge_module().merge_indexes([part], merged, projects=["pkg"], known_projects=["pkg"])
    assert b"\xff\xfe" + _MARK[2:] in merged.read_bytes()
    delta = _converter().convert(
        str(merged),
        {"pkg/a/a.ts", "pkg/b/b.ts"},
        [],
        "h" * 40,
        "b" * 40,
        source_root=str(root),
    )
    assert delta["files"] == []
    assert delta["skipped_files"] == ["pkg/a/a.ts", "pkg/b/b.ts"]
