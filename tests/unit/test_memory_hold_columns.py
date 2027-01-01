"""Who pinned and who verified a memory, and when somebody last said it is still true: a
mark goes with the hold it describes, a confirmation with the text it was of, and every
read of a head's attestation reads the confirmation too."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.hashing import sha256_text
from server.memory.api.models_bulk import _BulkSetEntry
from server.memory.app import bulk_rows
from server.memory.store import pg_memory, rows
from server.memory.store.rows import MemoryRow, build_memory_version_row, build_revision_row
from tests.unit.schema_ddl import columns, view_select

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2031, 1, 2, 3, 4)
HOLD_COLUMNS = ("pinned_by", "verified_via", "confirmed_at")
A, B = "Refunds take five days.", "Refunds take ten days."
HELD: dict[str, Any] = {
    "pinned": True,
    "pinned_by": "agent",
    "verified_by": "user:ann",
    "verified_at": NOW,
    "verified_sha256": sha256_text(A),
    "verified_via": "agent",
    "confirmed_at": NOW,
}


def _row(**over: Any) -> MemoryRow:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_id": "00000000-0000-4000-8000-000000000001",
        "memory_key": "policy",
        "memory_type": "semantic",
        "value": A,
        "content_sha256": sha256_text(A),
        "version": 1,
        "confidence": 1.0,
        "pinned": False,
        "expires_at": None,
        "created_at": NOW,
    }
    return MemoryRow(**(fields | over))


def _marks(row: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(row[c] for c in HOLD_COLUMNS)


def _revised(row: MemoryRow, text: str) -> MemoryRow:
    """The head after a `memory.set` of `text` over `row`."""
    new = {"value": text, "content_sha256": sha256_text(text), "version": row.version + 1}
    return rows._hydrate(build_revision_row(row, new))


def test_a_new_text_was_never_confirmed() -> None:
    """A, B, A: the second A is not the text anybody confirmed, though its hash is that of
    the text the attestation names."""
    back = _revised(_revised(_row(**HELD), B), A)
    assert (back.verified_via, back.confirmed_at) == ("agent", None)
    said = build_memory_version_row(_row(**HELD), version=2, value=B, confirmed_at=NOW)
    assert said["confirmed_at"] == NOW  # a write that confirms its own text says so


def test_revision_carries_the_verification_mark() -> None:
    revised = build_revision_row(_row(**HELD), {"value": B, "content_sha256": sha256_text(B)})
    assert (revised["verified_by"], revised["verified_via"]) == ("user:ann", "agent")
    revoked = build_memory_version_row(_row(**HELD), version=2, verified_by="", verified_at=None)
    assert revoked["verified_via"] == ""


def test_unpin_clears_the_mark() -> None:
    assert build_memory_version_row(_row(**HELD), version=2)["pinned_by"] == "agent"
    assert build_memory_version_row(_row(**HELD), version=2, pinned=0)["pinned_by"] == ""


def test_the_same_text_keeps_every_mark() -> None:
    touched = build_memory_version_row(_row(**HELD), version=2, tags=["x"])
    assert _marks(touched) == ("agent", "agent", NOW)


def test_sparse_row_drops_the_defaults() -> None:
    stored = pg_memory.sparse_row(pg_memory.encode_row(build_memory_version_row(_row(), version=1)))
    assert not stored.keys() & set(HOLD_COLUMNS)


def test_pg_sparse_head_round_trip() -> None:
    for held, marks in ((HELD, ("agent", "agent", NOW)), ({}, ("", "", None))):
        row = build_memory_version_row(_row(**held), version=1)
        back = pg_memory.decode_row(pg_memory.sparse_row(pg_memory.encode_row(row)))
        assert _marks(back) == marks


def test_the_marks_leave_the_recovery_hash_as_it_was() -> None:
    marked = _row(pinned_by="agent", verified_via="agent", confirmed_at=NOW)
    assert rows.memory_head_state(marked) == rows.memory_head_state(_row())


def test_memory_versions_carries_the_columns() -> None:
    m = re.fullmatch(r"SELECT(.*?)FROM loom\.memory", view_select("memory_versions_mv"), re.S)
    copied = {t.strip() for t in m.group(1).split(",")} if m else set()
    for c in HOLD_COLUMNS:
        assert columns("memory_versions")[c] == columns("memory")[c] and c in copied


# -- memory.bulk_set: a batch's rows are built over the stored head and settled in order


async def _settled(*entries: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows of a batch over one held key whose stored text is A, each entry's `value`
    and `pinned`, as `settle_steps` leaves them. Each sets an expiry, so none is unchanged."""
    live = _row(**HELD)
    state = bulk_rows._BulkWriteState()
    state.now_utc = NOW
    state.existing_rows = {"policy": live}
    state.existing_sha = {"policy": live.content_sha256}
    state.existing_pinned = {"policy": True}
    for n, e in enumerate(entries, 2):
        new = {
            "memory_key": "policy",
            "value": e["value"],
            "content_sha256": sha256_text(e["value"]),
            "pinned": int(e.get("pinned", False)),
            "version": n,
        }
        entry = _BulkSetEntry(memory_key="policy", ttl_seconds=60, **e)
        result = SimpleNamespace(memory_key="policy")
        row = bulk_rows._full_version_row(state, new, NOW)
        bulk_rows._keep_row(state, row, entry, result, own_level="", base_tags=[])  # type: ignore[arg-type]

    async def never_judged(_step: Any) -> None:
        raise AssertionError("a step without a verdict is not judged again")

    await bulk_rows.settle_steps(state, never_judged)
    return state.memory_rows


async def test_a_batch_that_repeats_the_text_keeps_the_pin_with_its_mark() -> None:
    (row,) = await _settled({"value": A})
    assert (row["pinned"], *_marks(row)) == (1, "agent", "agent", NOW)


async def test_a_batch_that_brings_the_text_back_does_not_confirm_it() -> None:
    first, second = await _settled({"value": B, "pinned": True}, {"value": A, "pinned": True})
    assert (first["confirmed_at"], second["confirmed_at"]) == (None, None)


# -- every reader of the attestation

# The reads of `verified_at` that select no head for a reader of its marks.
NOT_A_HEAD_READ = {
    # the attested decisions with no review record yet
    "server/memory/store/decision_reviews.py": {"attested_without_records"},
    # what a person's own edit writes over a text a person verified
    "server/memory/domain/protection.py": {"vouched"},
    # what a run wrote, to keep or expire: an attested row stays
    "server/memory/app/run_retention.py": {"_written_rows", "load_run_rows"},
}


def _literals(top: ast.AST) -> Iterator[str]:
    """The column lists under `top`: each string and f-string that is no docstring, and
    each tuple, list, set and dict of names."""
    skip = {id(n.value) for n in ast.walk(top) if isinstance(n, ast.Expr)}
    for node in ast.walk(top):
        if isinstance(node, ast.JoinedStr):
            skip.update(id(v) for v in node.values)
            yield "".join(str(v.value) for v in node.values if isinstance(v, ast.Constant))
        elif isinstance(node, ast.Tuple | ast.List | ast.Set | ast.Dict):
            items = node.keys if isinstance(node, ast.Dict) else node.elts
            names = [i for i in items if isinstance(i, ast.Constant)]
            skip.update(id(i) for i in names)
            yield " ".join(str(i.value) for i in names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # one name alone is a lookup in a row read elsewhere
            if id(node) not in skip and node.value != "verified_at":
                yield node.value


def test_every_reader_of_verified_at_reads_confirmed_at() -> None:
    """A read of a head that leaves the column out would show every mark a person cleared
    as standing."""
    missing: dict[str, set[str]] = {}
    files = [*(ROOT / "server/memory").rglob("*.py")]
    files.append(ROOT / "server/identity/app/namespace_validate.py")
    for path in files:
        source = path.read_text()
        for top in ast.parse(source).body if "verified_at" in source else ():
            words = [set(re.findall(r"\w+", text)) for text in _literals(top)]
            if any("verified_at" in w and "confirmed_at" not in w for w in words):
                name = getattr(top, "name", None) or ast.unparse(top).split(maxsplit=1)[0]
                missing.setdefault(str(path.relative_to(ROOT)), set()).add(name)
    assert missing == NOT_A_HEAD_READ


@pytest.mark.parametrize("column", HOLD_COLUMNS)
def test_a_first_version_takes_the_table_default(column: str) -> None:
    first = rows.build_first_version_row(
        {"org": "acme", "namespace": "team", "agent": "a", "memory_key": "k", "value": A},
        now=NOW,
    )
    assert first[column] == rows.FIRST_VERSION_DEFAULTS[column]
