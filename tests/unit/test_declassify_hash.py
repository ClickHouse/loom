"""The preview hash of a declassification covers the selector, the entries dropped and each
row's table, key and version, never counts or titles."""

from __future__ import annotations

from server.memory.api.models_declassify import GovernanceDeclassifyInput
from server.memory.app.declassify import preview_hash

ROWS = [("loom.memory", "team~derived", "-", "-", "-", "k1", 5)]


def _input(**fields: object) -> GovernanceDeclassifyInput:
    return GovernanceDeclassifyInput(
        org="acme", namespace="team", drop_namespaces=["legal"], **fields
    )


def test_the_same_selection_hashes_the_same() -> None:
    assert preview_hash(_input(run="r1"), ["legal#0"], ROWS) == preview_hash(
        _input(run="r1"), ["legal#0"], list(reversed(ROWS))
    )


def test_a_new_row_a_new_version_or_another_drop_changes_it() -> None:
    held = preview_hash(_input(run="r1"), ["legal#0"], ROWS)
    more = [*ROWS, ("loom.documents", "team~derived", "kb://a", 2)]
    assert preview_hash(_input(run="r1"), ["legal#0"], more) != held
    newer = [("loom.memory", "team~derived", "-", "-", "-", "k1", 6)]
    assert preview_hash(_input(run="r1"), ["legal#0"], newer) != held
    assert preview_hash(_input(run="r1"), ["legal#0", "sales#0"], ROWS) != held
    assert preview_hash(_input(run="r2"), ["legal#0"], ROWS) != held


def test_a_reason_and_a_dry_run_flag_are_not_hashed() -> None:
    held = preview_hash(_input(run="r1"), ["legal#0"], ROWS)
    assert preview_hash(_input(run="r1", reason="checked"), ["legal#0"], ROWS) == held
    confirm = _input(run="r1", dry_run=False, preview_sha256=held)
    assert preview_hash(confirm, ["legal#0"], ROWS) == held
