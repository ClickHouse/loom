"""`memory.list` with `deleted_only` says which deleted rows a restore would refuse: the
rows whose stored text the refusal policy of their user matches, for a caller who holds
the role `memory.restore` needs. The mark rides every projection, and a row that was not
probed says nothing."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import pg
from server.core.datetimes import naive_utc_now
from server.identity.domain.read_scope import ReadFilters, read_filters_bound
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryListInput, _MemoryListEntry
from server.memory.app import query as mq
from server.memory.app import restore_marks
from server.memory.store import refusals as refusal_store
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape
from server.operations import read_projection
from server.operations.base import Role
from server.settings.catalog import OP_BUDGETS_P99_MS, OP_SHAPE_BUDGETS_P99_MS
from tests.unit.test_memory_refusals import _Policy

ORG, NS = "acme", "team"
# What memory.delete refused, and the same text as a later row holds it.
DELETED = "the copper lark sings at dawn."
DELETED_RESPELLED = "The Copper  Lark sings at DAWN."
EXPIRED = "The rollout plan is on the wiki."


def _row(key: str, value: Any, *, user: str = "u", deleted: bool = True, **more: Any) -> MemoryRow:
    """A row of a list page, whose `value` is the stored preview as the page read it."""
    columns: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "agent": "bot",
        "user_id": user,
        "session_id": "-",
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_OID, key)),
        "memory_key": key,
        "value": value,
        "memory_type": "semantic",
        "confidence": 1.0,
        "version": 7,
        "created_at": datetime(2026, 9, 1),
        "expires_at": None,
        "tombstoned_at": naive_utc_now() - timedelta(days=1) if deleted else None,
        "pinned": False,
    }
    return MemoryRow(**columns | more)


@pytest.fixture
def page(monkeypatch: pytest.MonkeyPatch) -> list[MemoryRow]:
    """The rows the store lists, in a namespace whose version does not move and whose
    rows no instruction file names."""
    rows: list[MemoryRow] = []

    async def nsv(org: str, ns: str) -> int:
        return 0

    async def count(identity: Any, **k: Any) -> int:
        return len(rows)

    async def no_refs(input: Any, sha256_by_id: dict[str, str]) -> dict[str, Any]:
        return {}

    async def listed(*a: Any, **k: Any) -> list[MemoryRow]:
        return list(rows)

    async def same(found: list[MemoryRow], **k: Any) -> list[MemoryRow]:
        return found

    monkeypatch.setattr(memory_repo, "namespace_version", nsv)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count)
    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", same)
    monkeypatch.setattr(memory_repo, "recovered_rows", same)
    monkeypatch.setattr(mq, "_instruction_refs", no_refs)
    mq.reset_list_counts_cache()
    return rows


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> _Policy:
    """The refusal policy of the namespace: user `u` deleted `DELETED` with memory.delete."""
    ledger = _Policy().holding("identity", "u", DELETED)
    monkeypatch.setattr(restore_marks, "get_client", lambda: ledger)
    return ledger


@pytest.fixture
def notes() -> Iterator[list[str]]:
    """The `degraded` notes of the request."""
    degradations.begin()
    yield degradations.current
    degradations.begin()


@pytest.fixture
def as_caller() -> Iterator[Any]:
    """Run the rest of the test as a principal, and leave none bound."""

    def bind(*roles: Role) -> AuthInfo:
        auth = AuthInfo(
            subject="vera",
            org=ORG,
            namespaces=(NS,),
            roles=roles,
            session_id="",
            is_service_account=False,
        )
        set_current_auth(auth)
        return auth

    yield bind
    set_current_auth(None)


async def _listed(**asked: Any) -> dict[str, dict[str, Any]]:
    """The page's entries as the wire carries them, by key."""
    out = await mq._handle_memory_list(MemoryListInput(org=ORG, namespace=NS, agent="*", **asked))
    return {e["memory_key"]: e for e in out.model_dump()["entries"]}


async def test_a_deleted_page_marks_only_the_row_whose_text_is_refused(
    page: list[MemoryRow], policy: _Policy
) -> None:
    """One tombstone holds the text a delete refused, in another case and spacing, and
    one is an expiry's. Fails when the first carries no mark, so the page offers a
    Restore that cannot work, or when the second carries one."""
    page += [_row("deleted", DELETED_RESPELLED), _row("expired", EXPIRED)]
    entries = await _listed(deleted_only=True)
    assert entries["deleted"]["restore_refused"] is True
    assert "restore_refused" not in entries["expired"]


async def test_a_list_that_did_not_ask_for_deleted_rows_reads_no_refusal(
    page: list[MemoryRow], policy: _Policy
) -> None:
    """The same tombstone listed among the live rows. Fails when a list other than the
    recovery view pays the policy read or carries the mark."""
    page.append(_row("deleted", DELETED_RESPELLED))
    entries = await _listed(include_tombstoned=True)
    assert "restore_refused" not in entries["deleted"]
    assert policy.sent == []


async def test_a_viewer_gets_no_mark_and_no_refusal_is_read(
    page: list[MemoryRow], policy: _Policy, as_caller: Any
) -> None:
    """Fails when a caller without the role `memory.restore` needs learns which deleted
    texts the policy holds."""
    page.append(_row("deleted", DELETED_RESPELLED))
    as_caller(Role.VIEWER)
    assert "restore_refused" not in (await _listed(deleted_only=True))["deleted"]
    assert policy.sent == []
    as_caller(Role.WRITER)
    assert (await _listed(deleted_only=True))["deleted"]["restore_refused"] is True


async def test_a_token_bounded_to_one_user_gets_no_mark(
    page: list[MemoryRow], policy: _Policy, as_caller: Any
) -> None:
    """The gate refuses `memory.restore` to a token bounded below the namespace, whatever
    its role. Fails when such a writer is served the mark."""
    page.append(_row("deleted", DELETED_RESPELLED))
    auth = as_caller(Role.WRITER)
    with read_filters_bound(auth, ReadFilters(scope="own_user", user_id="u", session_id=None)):
        assert "restore_refused" not in (await _listed(deleted_only=True))["deleted"]
    assert policy.sent == []


async def test_a_refusal_marks_only_the_rows_of_the_user_it_was_recorded_for(
    page: list[MemoryRow], policy: _Policy
) -> None:
    """A point deletion refuses the text for its own user. Fails when another user's
    tombstone of the same text, whose restore the fence admits, is marked."""
    page += [_row("mine", DELETED), _row("theirs", DELETED, user="v")]
    entries = await _listed(deleted_only=True)
    assert entries["mine"]["restore_refused"] is True
    assert "restore_refused" not in entries["theirs"]


async def test_only_a_deleted_row_whose_whole_value_was_read_is_probed(
    page: list[MemoryRow], policy: _Policy
) -> None:
    """A preview cut at the stored length is not the value a restore writes, a row past
    its expiry is not deleted yet, a redacted row holds no text to bring back, and the
    list sends nothing derived from the value of a `high` row. Fails when any of them is
    marked from what the page read: for the `high` row, a writer who had a guessed text
    refused would learn whether the hidden value holds it."""
    page += [
        _row("cut", DELETED + " and more", value_truncated=True),
        _row("waiting", DELETED, deleted=False, expires_at=naive_utc_now() - timedelta(hours=1)),
        _row("redacted", DELETED, redacted_at=naive_utc_now()),
        _row("high", DELETED, sensitivity="high"),
        _row("empty", None),
    ]
    entries = await _listed(deleted_only=True)
    assert [k for k, e in entries.items() if "restore_refused" in e] == []
    assert policy.sent == []


async def test_the_mark_rides_a_projection_that_does_not_name_it(
    page: list[MemoryRow], policy: _Policy
) -> None:
    """A page names the fields it reads and a replica a build behind would refuse this
    one by name. Fails when a projected entry drops the mark."""
    page += [_row("deleted", DELETED_RESPELLED), _row("expired", EXPIRED)]
    entries = await _listed(deleted_only=True, fields=["tombstoned_at"])
    assert entries["deleted"]["restore_refused"] is True
    assert entries["expired"].keys() >= {"memory_key", "tombstoned_at"}
    assert "restore_refused" not in entries["expired"]
    assert "restore_refused" in read_projection.LIST_ENTRY_ALWAYS


async def test_a_policy_read_that_fails_leaves_the_marks_out_and_says_so(
    page: list[MemoryRow], policy: _Policy, monkeypatch: pytest.MonkeyPatch, notes: Any
) -> None:
    """`memory.restore` stays the gate. Fails when a failed read fails the list, or when
    the answer does not say its marks are missing."""

    async def away(*a: Any, **k: Any) -> list[dict[str, Any]]:
        raise RuntimeError("the refusal table is away")

    monkeypatch.setattr(policy, "query_all", away)
    page.append(_row("deleted", DELETED_RESPELLED))
    assert "restore_refused" not in (await _listed(deleted_only=True))["deleted"]
    assert notes() == ["memory.list: restore_refusals_unread (RuntimeError)"]


async def test_a_page_past_the_time_bound_keeps_the_marks_read_so_far(
    page: list[MemoryRow], policy: _Policy, monkeypatch: pytest.MonkeyPatch, notes: Any
) -> None:
    """Two batches of rows, the match of the second never answered. Fails when the list
    waits past its bound for the marks, drops those of the batch that was matched, or
    does not say the rest are missing. Only the batch that hangs waits for the bound."""
    match = refusal_store.refused_sized
    calls = 0

    async def second_hangs(ch: Any, reads: Any) -> list[bool]:
        nonlocal calls
        calls += 1
        if calls > 1:
            await asyncio.Event().wait()
        return await match(ch, reads)

    monkeypatch.setattr(refusal_store, "refused_sized", second_hangs)
    rows = [_row(f"k{n:03}", DELETED) for n in range(restore_marks.PROBE_ROWS + 1)]
    entries = [_MemoryListEntry.model_construct(restore_refused=False) for _ in rows]
    await restore_marks.mark_restore_refused(
        ORG, NS, list(zip(entries, rows, strict=True)), narrowed=False, within_s=1.0
    )
    assert [e.restore_refused for e in entries] == [True] * restore_marks.PROBE_ROWS + [False]
    assert notes() == ["memory.list: restore_refusals_unread (TimeoutError)"]


async def test_a_page_that_reads_the_policy_is_held_to_that_shapes_budget(
    page: list[MemoryRow], policy: _Policy, as_caller: Any
) -> None:
    """The match may add its whole bound to a page. Fails when such a page is held to
    the budget of a list that reads no policy, or when a caller who gets no mark is
    priced for a read that was not made."""
    page.append(_row("deleted", DELETED_RESPELLED))
    as_caller(Role.VIEWER)
    await _listed(deleted_only=True)
    assert current_budget_shape() == ""
    as_caller(Role.WRITER)
    await _listed(deleted_only=True)
    assert current_budget_shape() == restore_marks.SHAPE
    priced = OP_SHAPE_BUDGETS_P99_MS["memory.list"][restore_marks.SHAPE]
    assert priced >= OP_BUDGETS_P99_MS["memory.list"] + restore_marks.PROBE_WITHIN_S * 1000


async def _batches(ledger: _Policy, probes: list[Any], batch: int) -> list[list[bool]]:
    return [part async for part in refusal_store.refused_probes(ledger, probes, batch)]


@pytest.mark.parametrize("native", [False, True], ids=["clickhouse", "postgres"])
async def test_the_probes_named_are_those_the_policy_matches_alone(
    monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    """Each probe is answered as `refused_values` answers it alone, on either authority,
    a batch at a time after one read of the sizes of every probe's scopes. Fails when a
    batch names a row whose restore the fence admits or leaves out one it refuses, when
    a batch reads the sizes again, or when a namespace that holds no refusal is sent
    more than that one read."""
    ledger = (
        _Policy("the namespace erased this")
        .holding("identity", "u", DELETED)
        .holding("identity", "v", "only v deleted this")
    )
    serving = [ledger]

    @asynccontextmanager
    async def connection() -> AsyncIterator[_Policy]:
        yield serving[-1]

    if native:
        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "connection", connection)
    values = [
        ("u", DELETED_RESPELLED),
        ("u", f"Note: {DELETED} Then more."),
        ("u", "only v deleted this"),
        ("v", "only v deleted this"),
        ("v", DELETED),
        ("w", {"note": "the namespace erased this"}),
        ("w", EXPIRED),
    ]
    alone = [
        await refusal_store.refused_values(ledger, (ORG, NS, user), [value], erasure_only=False)
        for user, value in values
    ]
    assert alone == [True, True, False, True, False, True, False]
    ledger.sent.clear()
    probes = [
        refusal_store.read_probe((ORG, NS, user), [value], erasure_only=False)
        for user, value in values
    ]
    assert await _batches(ledger, probes, 3) == [alone[:3], alone[3:6], alone[6:]]
    sizes, _binds = refusal_store.read_sizes_leg(probes, ["u", "v", "w"])
    assert ledger.sent.count(refusal_store._PG_SIZES if native else sizes) == 1
    assert await _batches(ledger, [], 3) == []
    serving.append(_Policy())
    assert await _batches(serving[-1], probes, 3) == [[False] * 3, [False] * 3, [False]]
    assert len(serving[-1].sent) == 1


def test_an_entry_says_nothing_of_a_restore_unless_it_would_be_refused() -> None:
    def entry(**over: Any) -> dict[str, Any]:
        row = _MemoryListEntry(
            memory_key="k",
            memory_type="semantic",
            confidence=1.0,
            version=1,
            created_at="2026-09-19T00:00:00Z",
            **over,
        )
        return row.model_dump()

    assert "restore_refused" not in entry()
    assert entry(restore_refused=True) == entry() | {"restore_refused": True}
