"""Reviewed conflict decisions are accepted in a bounded, partial batch."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.api.models_conflicts import (
    ConflictsBulkAcceptInput,
    ConflictsResolveOutput,
)


def _item(memory_id: str, peer_id: str, sha_a: str, sha_b: str) -> dict[str, str]:
    return {
        "memory_id": memory_id,
        "peer_id": peer_id,
        "memory_sha256": sha_a,
        "peer_sha256": sha_b,
    }


def test_bulk_accept_input_is_bounded() -> None:
    with pytest.raises(ValidationError):
        ConflictsBulkAcceptInput(
            org="o",
            namespace="n",
            items=[
                {
                    "memory_id": str(i),
                    "peer_id": "peer",
                    "memory_sha256": "a" * 64,
                    "peer_sha256": "b" * 64,
                }
                for i in range(101)
            ],
        )


def test_bulk_accept_is_admin_only_and_hidden_from_mcp() -> None:
    from server.memory.api.ops_conflicts import conflicts_bulk_accept
    from server.operations.base import Role
    from server.operations.reach import mcp_reach

    assert conflicts_bulk_accept.required_role == Role.ADMIN
    assert not mcp_reach("conflicts.bulk_accept")


@pytest.mark.parametrize("mode", ["no_delete", "read_only"])
def test_bulk_accept_rechecks_loser_deletion_lock_at_write_fence(mode: str) -> None:
    from server.memory.app.conflicts_ops import _bulk_loser_is_locked

    loser = SimpleNamespace(memory_id="loser", lock_mode=mode, lock_until=None)
    assert _bulk_loser_is_locked(loser, "winner")


@pytest.mark.asyncio
@pytest.mark.parametrize("relabelled", ["winner", "loser"])
async def test_bulk_settlement_refuses_a_head_relabelled_after_review(monkeypatch, relabelled):
    from server.memory.api.models_conflicts import ConflictsResolveInput
    from server.memory.app import conflicts_ops
    from server.memory.store import conflicts as conflicts_repo

    winner = SimpleNamespace(
        memory_id="winner",
        pinned=False,
        sensitivity="",
        status="conflicted",
        conflict_with=["loser"],
    )
    loser = SimpleNamespace(
        memory_id="loser",
        pinned=False,
        sensitivity="",
        status="conflicted",
        conflict_with=["winner"],
    )

    async def head(*args):
        return winner

    async def sides(*args):
        return winner, {"loser": loser}, ["loser"]

    async def settle(*args, skip, **kwargs):
        # The sweep lands after the pair was checked, before the write reads it.
        (winner if relabelled == "winner" else loser).sensitivity = "high"
        assert skip(winner if relabelled == "winner" else loser)
        return None

    monkeypatch.setattr(conflicts_ops, "_head", head)
    monkeypatch.setattr(conflicts_ops, "_sides", sides)
    monkeypatch.setattr(conflicts_repo, "settle", settle)
    protected: set[str] = set()
    result = await conflicts_ops._resolve_conflict(
        ConflictsResolveInput(
            org="o", namespace="n", memory_id="winner", peer_id="loser", decision="revise"
        ),
        expected_sha256={"winner": "a", "loser": "b"},
        expected_versions={"winner": 1, "loser": 1},
        write_fence_protected=protected,
    )
    assert not result.resolved
    assert protected == {relabelled}


@pytest.fixture(autouse=True)
def exceptions(monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[str, str]]:
    from server.memory.store import conflicts

    saved: dict[str, tuple[str, str]] = {}

    async def pair(org: str, namespace: str, first: str, second: str) -> tuple[str, str] | None:
        return saved.get(second) if first == "k1" else None

    monkeypatch.setattr(conflicts, "allowed_pair", pair)
    return saved


def _row(memory_id: str, peer: str, sha: str, key: str) -> SimpleNamespace:
    return SimpleNamespace(
        memory_id=memory_id,
        namespace="ns",
        agent="a",
        user_id="u",
        session_id="s",
        memory_key=key,
        value_text=f'"Office {key}"',
        content_sha256=sha,
        status="conflicted",
        conflict_with=[peer],
        pinned=False,
        sensitivity="",
        tombstoned_at=None,
        version=1,
        valid_at=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["winner", "loser"])
async def test_a_date_corrected_during_bulk_acceptance_stops_the_write(
    monkeypatch: pytest.MonkeyPatch, side: str
) -> None:
    import server.memory.store as memory_repo
    from server.memory.app import conflict_resolver as resolver
    from server.memory.app import conflicts_ops
    from server.memory.store import conflicts as store
    from server.memory.store import key_write_lock

    winner = _row("winner", "loser", "a" * 64, "k1")
    loser = _row("loser", "winner", "b" * 64, "k2")
    rows = {"winner": winner, "loser": loser}
    winner.valid_at = "2025-10-03"
    loser.valid_at = "2025-10-01"

    async def read(mid: str, **kwargs: object) -> SimpleNamespace:
        return rows[mid]

    @asynccontextmanager
    async def hold(*args: str, for_review: bool) -> AsyncIterator[None]:
        yield

    async def adjust_date(org: str) -> bool:
        # The hashes stay the same but the order is now reversed.
        row = rows[side]
        rows[side] = SimpleNamespace(
            **(
                vars(row)
                | dict(valid_at="2025-09-30" if side == "winner" else "2025-10-04", version=2)
            )
        )
        return False

    calls = []

    async def settle(*args, skip, **kwargs):
        calls.append(side)
        assert skip(rows[side])
        return None

    day = 86_400 * 10**9
    monkeypatch.setattr(memory_repo, "get_by_id", read)
    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", hold)
    monkeypatch.setattr(
        resolver,
        "_assertion_order",
        lambda *args: _async_value(
            resolver.AssertionOrder({"winner": (2 * day, 0), "loser": (0, 0)}, [])
        ),
    )
    monkeypatch.setattr(resolver, "_outranked", lambda *args: _async_value(False))
    monkeypatch.setattr(resolver.queue, "under_erasure", adjust_date)
    monkeypatch.setattr(store, "settle", settle)
    body = ConflictsBulkAcceptInput(
        org="org", namespace="ns", items=[_item("winner", "loser", "a" * 64, "b" * 64)]
    )
    result = await conflicts_ops._resolve_reviewed_pair(body, body.items[0])
    assert calls == [side]
    assert isinstance(result, ConflictsResolveOutput) and not result.resolved


@pytest.mark.asyncio
async def test_each_item_settles_on_its_own_at_the_reviewed_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.memory.store as memory_repo
    from server.memory.api.models_conflicts import ConflictsResolveInput
    from server.memory.app import conflict_resolver as resolver
    from server.memory.app import conflicts_ops
    from server.memory.store import key_write_lock
    from server.observability import audit

    sha_a, sha_b = "a" * 64, "b" * 64
    rows = {
        "winner": _row("winner", "loser", sha_a, "k1"),
        "loser": _row("loser", "winner", sha_b, "k2"),
        "changed": _row("changed", "peer", "f" * 64, "k3"),
        "peer": _row("peer", "changed", "e" * 64, "k4"),
        "broken": _row("broken", "other", "c" * 64, "k5"),
        "other": _row("other", "broken", "d" * 64, "k6"),
    }

    async def get_by_id(memory_id: str, **_kwargs):
        if memory_id == "broken":
            raise OSError("read unavailable")
        return rows.get(memory_id)

    day = 86_400 * 10**9

    async def assertion_order(org: str, ns: str, pair_rows: list[object]):
        # The winner's statement is days newer, as the resolver retires.
        return resolver.AssertionOrder(
            {str(r.memory_id): ((2 if i == 0 else 0) * day, 0) for i, r in enumerate(pair_rows)},
            [],
        )

    @asynccontextmanager
    async def no_lease(*_key: str, for_review: bool) -> AsyncIterator[None]:
        assert for_review
        yield

    called: list[tuple[ConflictsResolveInput, dict[str, str] | None]] = []

    async def resolve(
        inp: ConflictsResolveInput,
        *,
        expected_sha256: dict[str, str] | None = None,
        expected_versions: dict[str, int] | None = None,
        write_fence_locked: set[str] | None = None,
        write_fence_protected: set[str] | None = None,
    ) -> ConflictsResolveOutput:
        assert expected_versions == {inp.memory_id: 1, inp.peer_id: 1}
        called.append((inp, expected_sha256))
        rows[inp.peer_id or ""].status = "superseded"
        rows[inp.memory_id].status, rows[inp.memory_id].conflict_with = "active", []
        return ConflictsResolveOutput(
            resolved=True, decision="revise", affected_memory_ids=[inp.peer_id or ""]
        )

    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(resolver, "_assertion_order", assertion_order)
    monkeypatch.setattr(resolver, "_undone", lambda *args: False)
    monkeypatch.setattr(resolver, "_outranked", lambda *args: _async_value(False))
    monkeypatch.setattr(resolver.queue, "under_erasure", lambda org: _async_value(False))
    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", no_lease)
    monkeypatch.setattr(conflicts_ops, "_resolve_conflict", resolve)
    monkeypatch.setattr(audit, "emit", _audit_emit)
    out = await conflicts_ops.handle_conflicts_bulk_accept(
        ConflictsBulkAcceptInput(
            org="org",
            namespace="ns",
            items=[
                _item("broken", "other", "c" * 64, "d" * 64),
                _item("winner", "loser", sha_a, sha_b),
                # The same pair again, and the other way round: settled by the first.
                _item("winner", "loser", sha_a, sha_b),
                _item("loser", "winner", sha_b, sha_a),
                # Revised after the person reviewed it.
                _item("changed", "peer", "0" * 64, "e" * 64),
            ],
        )
    )

    assert [(r.status, r.reason) for r in out.results] == [
        ("failed", "Item could not be resolved"),
        ("resolved", ""),
        ("stale", "A memory is no longer live"),
        ("stale", "A memory is no longer live"),
        ("stale", "Memory revision or conflict changed"),
    ]
    assert (out.requested, out.resolved, out.stale, out.failed) == (5, 1, 3, 1)
    assert len(called) == 1
    assert called[0][0].decision == "revise" and called[0][0].peer_id == "loser"
    assert called[0][1] == {"winner": sha_a, "loser": sha_b}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "held",
    [
        "loser_newer",
        "same_day",
        "outranked",
        "allow",
        "agreed",
        "units",
        "restated",
        "range",
        "inverted",
        "location",
        "coordinates",
        "current_units",
        "sites",
        "current_bounds",
    ],
)
async def test_a_pair_the_resolver_would_not_retire_is_refused(
    monkeypatch, held: str, exceptions
) -> None:
    import server.memory.store as memory_repo
    from server.memory.app import conflict_resolver as resolver
    from server.memory.app import conflicts_ops
    from server.memory.store import key_write_lock

    day = 86_400 * 10**9
    winner, loser = _row("winner", "loser", "a" * 64, "k1"), _row("loser", "winner", "b" * 64, "k2")
    when = {"loser_newer": (day, 3 * day), "same_day": (day + 1, day)}.get(held, (3 * day, day))
    if held == "allow":
        exceptions["k2"] = ("", "")
    if held == "agreed":
        winner.value_text = '"The owner changed from Riley to Morgan."'
        loser.value_text = '"The owner is Morgan."'
    if held == "restated":
        winner.value_text = '"The retry limit is 40, up from 12."'
        loser.value_text = '"The retry limit is 40."'
    if held == "range":
        winner.value_text = '"The maximum storage temperature is 5 degrees."'
        loser.value_text = '"The minimum storage temperature is -5 degrees."'
    if held == "inverted":
        winner.value_text = '"The maximum storage temperature is 5 degrees."'
        loser.value_text = '"The minimum storage temperature changed from 2 to 6 degrees."'
    if held == "location":
        winner.value_text = '"The temperature at latitude -45 changed from 10 to 15 degrees."'
        loser.value_text = '"The temperature at latitude 45 is 15 degrees."'
    if held == "coordinates":
        winner.value_text = '{"latitude": -45, "temperature": 15}'
        loser.value_text = '{"latitude": 45, "temperature": 15}'
    if held == "current_units":
        winner.value_text = (
            '"The maximum retry count for the sync service is 12 attempts, up from 10."'
        )
        loser.value_text = (
            '"The maximum retry delay for the sync service is 30 seconds, up from 20."'
        )
    if held == "sites":
        winner.value_text = '"The temperature at latitude -45 is 15 degrees."'
        loser.value_text = '"The temperature at latitude 45 is now 15 degrees."'
    if held == "current_bounds":
        winner.value_text = '"The minimum storage temperature is 6 degrees."'
        loser.value_text = '"The maximum storage temperature is now 5 degrees."'
    if held == "units":
        winner.value_text = '"The maximum retry count for batch import is 12 attempts."'
        loser.value_text = '"The wait between retries for batch import is 30 seconds."'
    if held == "same_day":
        # Both writers dated the fact to one day: no order between them.
        winner.valid_at = loser.valid_at = "2026-01-02"

    async def get_by_id(memory_id: str, **_kwargs):
        return {"winner": winner, "loser": loser}[memory_id]

    async def assertion_order(org: str, ns: str, pair_rows: list[object]):
        return resolver.AssertionOrder({"winner": (when[0], 0), "loser": (when[1], 0)}, [])

    @asynccontextmanager
    async def no_lease(*_key: str, for_review: bool) -> AsyncIterator[None]:
        assert for_review
        yield

    async def resolve(*args, **kwargs):
        raise AssertionError("a held pair is not settled")

    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(resolver, "_assertion_order", assertion_order)
    monkeypatch.setattr(resolver, "_outranked", lambda *a: _async_value(held == "outranked"))
    monkeypatch.setattr(resolver.queue, "under_erasure", lambda org: _async_value(False))
    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", no_lease)
    monkeypatch.setattr(conflicts_ops, "_resolve_conflict", resolve)
    out = await conflicts_ops.handle_conflicts_bulk_accept(
        ConflictsBulkAcceptInput(
            org="org", namespace="ns", items=[_item("winner", "loser", "a" * 64, "b" * 64)]
        )
    )
    reason = (
        "Undo or Allow both protects this pair"
        if held == "allow"
        else "The resolver leaves this pair to a person's decision"
    )
    assert [(r.status, r.reason) for r in out.results] == [("failed", reason)]


@pytest.mark.asyncio
async def test_a_pair_over_a_persons_pin_is_counted_as_protected(monkeypatch) -> None:
    import server.memory.store as memory_repo
    from server.memory.app import conflicts_ops
    from server.memory.domain import protection
    from server.memory.store import key_write_lock, protection_gate

    winner, loser = _row("winner", "loser", "a" * 64, "k1"), _row("loser", "winner", "b" * 64, "k2")
    loser.pinned = True

    async def get_by_id(memory_id: str, **_kwargs):
        return {"winner": winner, "loser": loser}[memory_id]

    async def people(org: str, namespace: str, **_kwargs):
        return frozenset({(org, namespace)})

    @asynccontextmanager
    async def no_lease(*_key: str, for_review: bool) -> AsyncIterator[None]:
        assert for_review
        yield

    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(protection_gate, "of", people)
    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", no_lease)
    out = await conflicts_ops.handle_conflicts_bulk_accept(
        ConflictsBulkAcceptInput(
            org="org", namespace="ns", items=[_item("winner", "loser", "a" * 64, "b" * 64)]
        )
    )
    assert [(r.status, r.reason) for r in out.results] == [("failed", protection.REASON)]
    assert out.skipped_protected == 1


class _RuleRead:
    """The client the review rule is read through. It fails on the reads numbered in
    `failing`, counted from 1, and finds no namespace row on the others: the rule is off."""

    def __init__(self, *failing: int) -> None:
        self.failing, self.reads = failing, 0

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.reads += 1
        if self.reads in self.failing:
            raise OSError("the namespaces table is away")
        return []


@pytest.mark.asyncio
@pytest.mark.review_gate  # the rule is read through the store's own read
async def test_an_item_whose_review_rule_read_failed_says_so_and_the_other_items_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service account accepts three shared pairs and the read of the review rule
    fails for the second. Fails when that item is answered as any other failure, with no
    word that it can be sent again; when a row or an audit event is written for it;
    when its degradation note is lost; or when an item beside it does not settle."""
    import server.memory.store as memory_repo
    from server.auth import context
    from server.auth.jwt import AuthInfo
    from server.memory.app import conflict_resolver as resolver
    from server.memory.app import conflicts_ops, review_routes
    from server.memory.domain import review_policy
    from server.memory.store import conflicts as conflicts_repo
    from server.memory.store import key_write_lock, protection_gate
    from server.observability import audit, degradations
    from server.operations.base import Role

    rows: dict[str, SimpleNamespace] = {}
    for n in (1, 2, 3):
        rows[f"w{n}"] = _row(f"w{n}", f"l{n}", "a" * 64, f"new-{n}")
        rows[f"l{n}"] = _row(f"l{n}", f"w{n}", "b" * 64, f"old-{n}")
    for row in rows.values():
        row.user_id = row.session_id = "-"  # the scope the whole namespace reads

    async def get_by_id(memory_id: str, **_kwargs):
        return rows.get(memory_id)

    day = 86_400 * 10**9

    async def assertion_order(org: str, ns: str, pair_rows: list[object]):
        return resolver.AssertionOrder(
            {str(r.memory_id): ((2 if i == 0 else 0) * day, 0) for i, r in enumerate(pair_rows)},
            [],
        )

    @asynccontextmanager
    async def no_lease(*_key: str, for_review: bool) -> AsyncIterator[None]:
        assert for_review
        yield

    settled: list[list[str]] = []

    async def settle(org: str, *, retire: list[str], **_kwargs) -> list[object]:
        settled.append(retire)
        return []

    audited: list[str] = []

    async def emit(event: str, *, subject: dict[str, str], **_kwargs) -> str:
        audited.append(subject["memory_id"])
        return "hash"

    bot = AuthInfo(
        subject="bot", org="org", namespaces=("ns",), roles=(Role.ADMIN,), is_service_account=True
    )
    monkeypatch.setattr(context, "current_auth", lambda: bot)
    monkeypatch.setattr(review_routes, "get_client", lambda: rule_read)
    monkeypatch.setattr(protection_gate, "_default_client", lambda: rule_read)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    monkeypatch.setattr(resolver, "_assertion_order", assertion_order)
    monkeypatch.setattr(resolver, "_undone", lambda *args: False)
    monkeypatch.setattr(resolver, "_outranked", lambda *args: _async_value(False))
    monkeypatch.setattr(resolver.queue, "under_erasure", lambda org: _async_value(False))
    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", no_lease)
    monkeypatch.setattr(conflicts_repo, "settle", settle)
    monkeypatch.setattr(conflicts_ops.webhooks, "announce", lambda events: _async_value(None))
    monkeypatch.setattr(audit, "emit", emit)
    rule_read = _RuleRead(2)
    degradations.begin()
    out = await conflicts_ops.handle_conflicts_bulk_accept(
        ConflictsBulkAcceptInput(
            org="org",
            namespace="ns",
            items=[_item(f"w{n}", f"l{n}", "a" * 64, "b" * 64) for n in (1, 2, 3)],
        )
    )

    # The 503's own text, and that the item is safe to send again.
    unread = "the namespace's rules could not be read; nothing was written. Send the item again."
    assert [(r.memory_id, r.status, r.reason) for r in out.results] == [
        ("w1", "resolved", ""),
        ("w2", "failed", unread),
        ("w3", "resolved", ""),
    ]
    assert unread == review_policy.ITEM_RULE_UNREAD and review_policy.RULE_UNREAD in unread
    assert (out.requested, out.resolved, out.stale, out.failed) == (3, 2, 0, 1)
    assert rule_read.reads == 3  # one read an item, never an earlier item's answer
    assert settled == [["l1"], ["l3"]]
    assert audited == ["w1", "w3"]
    assert degradations.current() == [
        f"conflicts.bulk_accept: item_unresolved (OVERLOADED: {review_policy.RULE_UNREAD})"
    ]


async def _async_value(value):
    return value


async def _audit_emit(*args, **kwargs):
    return "hash"
