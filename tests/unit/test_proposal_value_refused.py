"""A proposal whose text an earlier deletion refuses stays pending as `value_refused`,
and the rest of its batch is decided: `memory.proposal_decide` on clickhouse-local against
the real tables and the real deletion fence, and the ledger read that names the refused
rows against a stand-in ledger that keeps its statements."""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import pg
from server.core.errors import ValidationError
from server.core.hashing import sha256_value
from server.memory.store import refusals
from tests.unit.test_memory_refusals import _Policy
from tests.unit.test_proposal_decide import _Bench, _id, _row, needs_clickhouse
from tests.unit.test_proposal_decide import bench as bench  # the fixture

_DELETED = "a fact its writer deleted"
_REASON = "the value is refused by an earlier deletion; delete the proposal"


@pytest.fixture(autouse=True)
def refusal_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(refusals, "_writer", lambda: "human:t")


def _stored(text: str, user: str = "-", key: str = "k") -> dict[str, Any]:
    """The columns the deletion fence reads of a row that holds `text` under `user`."""
    identity = {"org": "o", "namespace": "n", "agent": "a", "user_id": user, "session_id": "-"}
    return refusals.content_policy_row({**identity, "memory_key": key}, text)


async def _delete(bench: _Bench, text: str, user: str = "-") -> None:
    """Record in the ledger that `user`'s writer deleted `text`, as a deletion does."""
    await refusals.record_clickhouse(bench.ch, [_stored(text, user)])


@needs_clickhouse
@pytest.mark.parametrize(("decision", "landed"), [("reject", "rejected"), ("accept", "active")])
async def test_a_refused_value_leaves_its_key_undecided_and_the_rest_land(
    bench: _Bench, decision: str, landed: str
) -> None:
    """Two identities each hold a proposal of deleted text beside one to keep, and a third
    holds the same text with no deletion of its own. Fails when the call is refused whole,
    when a refused row is written, audited or mirrored, or when a row the ledger does
    not refuse for its own identity is left pending."""
    texts = {
        "kept": ("a fact to keep", "-"),
        "deleted": (_DELETED, "-"),
        "kept-there": ("another fact to keep", "u1"),
        "deleted-there": (_DELETED, "u1"),
        "not-deleted-here": (_DELETED, "u2"),
    }
    await bench.seed(
        *(_row(n, key, text, user=user) for n, (key, (text, user)) in enumerate(texts.items(), 1))
    )
    await _delete(bench, _DELETED)
    await _delete(bench, _DELETED, "u1")
    before = await bench.landed()
    out = await bench.decide(
        decision, {key: sha256_value(text) for key, (text, _) in texts.items()}
    )
    written = ["kept", "kept-there", "not-deleted-here"]
    assert [(r.memory_key, r.decided, r.status, r.code, r.reason, r.memory_id) for r in out] == [
        ("kept", True, landed, "", "", _id(1)),
        ("deleted", False, "proposed", "value_refused", _REASON, _id(2)),
        ("kept-there", True, landed, "", "", _id(3)),
        ("deleted-there", False, "proposed", "value_refused", _REASON, _id(4)),
        ("not-deleted-here", True, landed, "", "", _id(5)),
    ]
    table = await bench.table()
    for key, n in (("deleted", 2), ("deleted-there", 4)):
        assert table[(key, _id(n))] == before[(key, _id(n))] == ("proposed", 1)
    assert {
        key: status for (key, _), (status, _) in table.items() if key in written
    } == dict.fromkeys(written, landed)
    assert [[s["memory_key"] for s in audit] for audit in bench.audits] == [["sentinel"], written]
    assert bench.mirrored == ["sentinel", *written]


@needs_clickhouse
async def test_a_second_refusal_fails_the_call(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger gains a deletion between the read that names the refused rows and the
    second insert. Fails when the call inserts a third time instead of failing, or when
    a row of the batch is written, audited or mirrored."""
    from server.memory import store as memory_repo

    meanwhile = "a fact deleted during the call"
    texts = {"kept": "a fact to keep", "deleted": _DELETED, "deleted-meanwhile": meanwhile}
    await bench.seed(*(_row(n, key, text) for n, (key, text) in enumerate(texts.items(), 1)))
    await _delete(bench, _DELETED)
    before = await bench.landed()
    named, insert = refusals.refused_rows, memory_repo.insert_versions_over_heads
    inserts: list[list[str]] = []

    async def named_then_another_deletion(ch: Any, rows: Any) -> list[int]:
        found = await named(ch, rows)
        await _delete(bench, meanwhile)
        return found

    async def counted(rows: list[dict[str, Any]], read: Any, **more: Any) -> int:
        inserts.append([r["memory_key"] for r in rows])
        return await insert(rows, read, **more)

    monkeypatch.setattr(refusals, "refused_rows", named_then_another_deletion)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", counted)
    with pytest.raises(ValidationError) as refused:
        await bench.decide("reject", {key: sha256_value(text) for key, text in texts.items()})
    assert refused.value.extra == {"reason": "forgotten"}
    assert inserts == [list(texts), ["kept", "deleted-meanwhile"]]
    assert await bench.table() == before
    assert len(bench.audits) == 1 and bench.mirrored == ["sentinel"]


@needs_clickhouse
async def test_a_refusal_the_ledger_names_no_row_for_fails_the_call(
    bench: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a refused insert whose refused rows the ledger cannot name is sent
    again, or answers as if its keys were decided."""
    from server.memory import store as memory_repo

    await bench.seed(_row(1, "kept", "a fact to keep"), _row(2, "deleted", _DELETED))
    await _delete(bench, _DELETED)
    before = await bench.landed()
    insert = memory_repo.insert_versions_over_heads
    inserts: list[int] = []

    async def names_none(_ch: Any, _rows: Any) -> list[int]:
        return []

    async def counted(rows: list[dict[str, Any]], read: Any, **more: Any) -> int:
        inserts.append(len(rows))
        return await insert(rows, read, **more)

    monkeypatch.setattr(refusals, "refused_rows", names_none)
    monkeypatch.setattr(memory_repo, "insert_versions_over_heads", counted)
    with pytest.raises(ValidationError) as refused:
        await bench.decide(
            "reject", {"kept": sha256_value("a fact to keep"), "deleted": sha256_value(_DELETED)}
        )
    assert refused.value.extra == {"reason": "forgotten"} and inserts == [2]
    assert await bench.table() == before and len(bench.audits) == 1


@pytest.mark.parametrize("postgres", [False, True])
async def test_the_refused_rows_are_named_in_the_same_reads_whatever_share_is_refused(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """A group of 256 rows beside a clean group of another user, on either storage
    authority. Fails when the fence probes a group more than once or mixes two groups,
    when naming 8 or 128 refused rows sends another statement than naming one does, when
    a row that is not refused is named, or when a call takes the Postgres locks more
    than once."""
    ledger = _Policy(_DELETED)
    fence = refusals._matches_postgres if postgres else refusals._matches_clickhouse
    probes: list[tuple[tuple[str, str, str], int]] = []
    locked: list[int] = []

    async def matches(client: Any, key: Any, inspected: list[Any], **more: Any) -> bool:
        probes.append((key, len(inspected)))
        return await fence(client, key, inspected, **more)

    @asynccontextmanager
    async def transaction() -> AsyncIterator[object]:
        yield ledger

    async def lock(_conn: Any, rows: Any) -> None:
        locked.append(len(rows))

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(refusals, "lock_postgres", lock)
    monkeypatch.setattr(
        refusals, "_matches_postgres" if postgres else "_matches_clickhouse", matches
    )
    clean = [_stored(f"a fact of another user {n}", "u1") for n in range(3)]

    async def named(deleted: set[int]) -> Counter[str]:
        """The statements sent to name the rows of `deleted`, which are the rows named."""
        probes.clear()
        ledger.sent.clear()
        group = [_stored(_DELETED if n in deleted else f"a fact to keep {n}") for n in range(256)]
        assert await refusals.refused_rows(ledger, [*group, *clean]) == sorted(deleted)
        assert sorted(probes) == [(("o", "n", "-"), 256), (("o", "n", "u1"), 3)]
        return Counter(ledger.sent)

    baseline = await named(set())
    one = await named({200})
    # Each group needs two fence statements. Only the matching group needs a batch.
    assert baseline.total() == 4 and baseline <= one
    batch = one - baseline
    assert batch.total() == 2
    if postgres:
        assert batch == Counter([refusals._PG_SIZES, refusals._PG_CANDIDATES])
    else:
        assert all(sql.startswith("SELECT DISTINCT ") and "{uids:" in sql for sql in batch)
    assert await named(set(range(0, 256, 32))) == one
    assert await named(set(range(0, 256, 2))) == one
    assert locked == ([259] * 4 if postgres else [])
