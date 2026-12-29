"""Liveness under argMax must not skip NULL.

`argMax(tombstoned_at, version)` ignores rows whose `tombstoned_at` is NULL,
so for a key that was tombstoned once and re-inserted live afterwards it
returns the OLD tombstone and the key reads as dead, hiding live rows from
the ingest key-diff and from the audit. The code plane reads liveness as
`argMax(tombstoned_at IS NULL, version) = 1`, the memory plane's idiom.
This guard keeps the NULL-skipping form out of the code plane's sources.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_CODE_REPO = sorted((ROOT / "server/code/store/index").glob("*.py"))
_CODE_PLANE = (
    *(str(p.relative_to(ROOT)) for p in _CODE_REPO),
    "server/code/app/index/packs.py",
    "server/code/app/index/dependents.py",
    "scripts/ops/code_edge_audit.py",
    "bench/code_dependents_replay.py",
)


def test_code_plane_never_decides_liveness_with_a_null_skipping_argmax() -> None:
    for rel in _CODE_PLANE:
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "argMax(tombstoned_at, version)" not in src, rel
        assert "argMax(tombstoned_at, created_at)" not in src, rel


def test_code_repo_liveness_reads_use_the_null_safe_idiom() -> None:
    # The counted reads, in `server/code/store/index/`, alias the idiom `is_live` and keep
    # live keys with `HAVING is_live = 1`. Two do not write that text, so `HAVING` counts two
    # fewer: `symbol_names_for_paths` filters with `WHERE is_live = 1` outside its keyed
    # subquery, and `edges_for_symbols` writes `is_live = 1` after a keyword it picks by the
    # direction it reads. A new read of this form changes both counts.
    src = "".join(p.read_text(encoding="utf-8") for p in _CODE_REPO)
    assert src.count("argMax(tombstoned_at IS NULL, version) AS is_live") == 27
    assert src.count("HAVING is_live = 1") == 25
