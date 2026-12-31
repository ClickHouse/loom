"""What a ClickHouse memory insert checks of its keys' current heads inside its fences
(`server/memory/store/write_fence.py::checked_write`): a write over a head a blacklist sweep
deleted since the write read it starts over, and a live copy of a row deleted since the copy
read it is refused, each before any other rule judges it, a copy written only over the heads
it read too, as the Postgres commit refuses it. An expected head written since is refused
before the admission with `heads_first`, and after it otherwise."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest

from server.core import pg
from server.memory.domain.expire_reasons import SWEEP_REASON_PREFIX, is_sweep_tombstone
from server.memory.store import (
    MemoryRow,
    lifecycle,
    pg_memory,
    pg_publish,
    refusals,
    review_gate,
    suite_gate,
    write_fence,
)
from server.memory.store.pg_memory import HeadMoved, SourceDeletedError
from server.memory.store.rows import IdentityKey, build_memory_version_row, identity_key
from server.memory.store.suite_gate import SuiteAnswer

_NOW = datetime(2026, 9, 12)
_DELETED = {"status": "tombstoned", "tombstoned_at": _NOW, "expire_reason": ""}
_SWEPT = _DELETED | {"expire_reason": f"{SWEEP_REASON_PREFIX}p1"}


def _row(version: int = 100, **over: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": "a secret",
        "confidence": 0.8,
        "version": version,
        "pinned": False,
        "created_at": _NOW,
        "expires_at": None,
    }
    return MemoryRow(**(base | over))


class _Fence:
    """`checked_write` over the heads `current` holds, its fences and rules faked."""

    def __init__(self) -> None:
        self.current: list[MemoryRow] = []
        self.admitted = 0

    async def write(self, row: MemoryRow, read: MemoryRow | None, **kw: Any) -> None:
        """One insert of `row` by a writer that read `read` as its key's head."""
        new = build_memory_version_row(row)
        async with write_fence.checked_write(
            [new],
            expected_heads=None,
            read_heads={identity_key(new): read},
            ch=None,  # type: ignore[arg-type]
            **kw,
        ):
            pass


@pytest.fixture
def fence(monkeypatch: pytest.MonkeyPatch) -> _Fence:
    f = _Fence()

    async def heads(keys: list[IdentityKey], **_: Any) -> dict[IdentityKey, MemoryRow]:
        return {key: head for head in f.current if (key := identity_key(head)) in keys}

    @asynccontextmanager
    async def section(_names: list[str], **_: Any) -> AsyncIterator[Any]:
        yield lambda _owes: None

    async def rules_for(*_: Any, **__: Any) -> review_gate.CommitRules:
        return review_gate.CommitRules({}, frozenset())

    async def no_suite(*_: Any) -> SuiteAnswer:
        return SuiteAnswer()

    async def allowed(_ch: Any, _rows: Any) -> None:
        return None

    def admit(*_: Any, **__: Any) -> None:
        f.admitted += 1

    monkeypatch.setattr(write_fence, "memory_rows_by_identity_keys", heads)
    monkeypatch.setattr(write_fence.lease_writes, "fenced_many", section)
    monkeypatch.setattr(write_fence, "_lease_client", lambda ch: ch)
    monkeypatch.setattr(write_fence.review_gate, "rules_for", rules_for)
    monkeypatch.setattr(suite_gate, "read", no_suite)
    monkeypatch.setattr(write_fence, "admit", admit)
    monkeypatch.setattr(refusals, "fence_slots", lambda _rows: ())
    monkeypatch.setattr(refusals, "check_clickhouse", allowed)
    return f


@pytest.mark.parametrize("tombstone", [90, 100, 102], ids=["below", "level", "above"])
@pytest.mark.parametrize("read", [_row(100), None], ids=["over_a_row", "over_no_row"])
async def test_a_value_write_over_a_sweeps_tombstone_it_did_not_read_starts_over(
    fence: _Fence, tombstone: int, read: MemoryRow | None
) -> None:
    """Fails when the write lands on a key a sweep deleted since it read the key: below the
    tombstone it is hidden, above it the refused text is live. A check by version order or by
    version alone passes some of the three."""
    fence.current = [_row(tombstone, **_SWEPT)]
    with pytest.raises(HeadMoved):
        await fence.write(_row(101, value="another text"), read, starts_over=True)
    # Before the rules: one of them would refuse the write over a head it is about to read
    # again.
    assert fence.admitted == 0


async def test_a_write_that_read_the_tombstone_lands(fence: _Fence) -> None:
    """Fails when the check forgets what the write read: its second pass, and every later
    write to the key, would start over for good."""
    swept = _row(102, **_SWEPT)
    fence.current = [swept]
    await fence.write(_row(104), swept, starts_over=True)
    assert fence.admitted == 1


@pytest.mark.parametrize(
    "head",
    [
        # Left to the lift, which moves the write above it.
        _DELETED,
        # A row restored with the sweep's marker is live.
        {"expire_reason": f"{SWEEP_REASON_PREFIX}p1"},
    ],
    ids=["a_plain_delete", "a_live_row_with_the_marker"],
)
async def test_only_a_sweeps_tombstone_starts_a_write_over(
    fence: _Fence, head: Mapping[str, Any]
) -> None:
    fence.current = [_row(102, **head)]
    assert not is_sweep_tombstone(fence.current[0])
    await fence.write(_row(104), _row(100), starts_over=True)
    assert fence.admitted == 1


@pytest.mark.parametrize("tombstone", [90, 100, 102], ids=["below", "level", "above"])
@pytest.mark.parametrize("deleted", [_DELETED, _SWEPT], ids=["by_a_delete", "by_a_sweep"])
@pytest.mark.parametrize("status", ["active", "conflicted", "superseded"])
async def test_a_copy_of_a_row_deleted_since_it_was_read_is_refused(
    fence: _Fence, tombstone: int, deleted: Mapping[str, Any], status: str
) -> None:
    """Fails when a copy stores a deleted row live again, or raises what only a value write
    has a loop for: its caller would answer 500."""
    fence.current = [_row(tombstone, **deleted)]
    with pytest.raises(SourceDeletedError):
        await fence.write(_row(104, status=status), _row(100), copies=True)
    assert fence.admitted == 0


@pytest.mark.parametrize(
    ("current", "row", "read"),
    [
        (_row(102, **_DELETED), _row(104, **_DELETED), _row(100)),
        (_row(102, **_DELETED), _row(104), _row(102, **_DELETED)),
        (_row(102, **_DELETED), _row(104), None),
        (_row(102), _row(104), _row(100)),
        (None, _row(104), _row(100)),
    ],
    ids=["a_tombstone", "a_restore", "over_no_row", "a_row_rewritten", "a_row_not_found"],
)
async def test_every_other_copy_lands(
    fence: _Fence, current: MemoryRow | None, row: MemoryRow, read: MemoryRow | None
) -> None:
    """Fails when the check refuses a second delete, a restore over the tombstone it read, or
    a copy whose row nobody deleted."""
    fence.current = [current] if current is not None else []
    await fence.write(row, read, copies=True)
    assert fence.admitted == 1


async def test_a_wildcard_write_over_its_swept_key_lands_beside_another_agents_row(
    fence: _Fence,
) -> None:
    """A write under the agent `*` reads the row of whichever agent holds the key. Fails when
    that row is compared with the tombstone of the `*` key itself: it differs on every pass,
    so the write would answer 503 for good."""
    other = _row(100, agent="b", memory_id="33333333-3333-3333-3333-333333333333")
    fence.current = [other, _row(90, agent="*", **_SWEPT)]
    await fence.write(_row(104, agent="*"), other, starts_over=True)
    assert fence.admitted == 1


@pytest.mark.parametrize("heads_first", [True, False])
async def test_heads_first_refuses_a_moved_expected_head_before_the_admission(
    fence: _Fence, monkeypatch: pytest.MonkeyPatch, heads_first: bool
) -> None:
    """A write over an expected head written since it was read, whose admission would refuse
    the row over that head. Fails when a write with `heads_first` lets the admission judge
    the moved head rather than refusing it as moved (`HeadChangedError`) first, or when one
    without it does not let the admission judge it first (here a required suite's
    refusal)."""
    from server.core.errors import ChecksRequiredError
    from server.memory.store.pg_memory import HeadChangedError

    judged: list[MemoryRow] = []

    def refused(_rows: Any, current: Mapping[IdentityKey, MemoryRow], **_: Any) -> None:
        judged.extend(current.values())
        raise ChecksRequiredError([])

    monkeypatch.setattr(write_fence, "admit", refused)
    fence.current = [_row(102, value="written since")]
    new = build_memory_version_row(_row(104))
    with pytest.raises(HeadChangedError if heads_first else ChecksRequiredError):
        async with write_fence.checked_write(
            [new],
            expected_heads={identity_key(new): _row(100)},
            ch=None,  # type: ignore[arg-type]
            heads_first=heads_first,
        ):
            pass
    assert [h.version for h in judged] == ([] if heads_first else [102])


class _Unsent:
    """A client every write below is refused before it sends to."""

    async def insert(self, *_: Any, **__: Any) -> None:
        raise AssertionError("a refused write sent its rows")


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("checked", ["exact", "guarded"])
async def test_a_copy_over_its_read_heads_of_a_row_deleted_since_answers_alike_on_both(
    fence: _Fence, monkeypatch: pytest.MonkeyPatch, checked: str, authority: str
) -> None:
    """A copy written only over the heads it read (`exact`, or beside a guarded head, as a
    status recompute and a judged conflict mark write), whose row was deleted after its read.
    Fails when ClickHouse answers a moved head's 503 where the Postgres commit refuses the
    deleted copy first: a batch would answer 503 on one authority and be written again from a
    fresh read on the other (`protection_gate.rejudged`), and a touch at a named version
    would not say that it may be sent again."""
    read = _row(100)
    beside = _row(100, memory_key="beside", memory_id="33333333-3333-3333-3333-333333333333")
    fence.current = [_row(102, **_DELETED), beside]
    if authority == "postgres":
        current = {identity_key(h): build_memory_version_row(h) for h in fence.current}

        async def commit(_rows: Any, *, admission: pg_memory.Admission, **_: Any) -> None:
            # The commit's checks of its heads, in its order: a copy's deletion first.
            pg_memory._refuse_deleted_copies(admission, current)
            assert admission.recheck is not None
            for key in admission.head_keys:
                admission.recheck(key, current.get(key))
            raise AssertionError("a refused write committed its rows")

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_publish, "commit", commit)
    with pytest.raises(SourceDeletedError):
        await lifecycle.insert_versions_over_heads(
            [build_memory_version_row(read, version=104)],
            [read],
            ch=_Unsent(),  # type: ignore[arg-type]
            exact=checked == "exact",
            guard_heads={identity_key(beside): beside} if checked == "guarded" else None,
        )
    # Before the rules, as `checked_write` orders a copy's check.
    assert fence.admitted == 0
