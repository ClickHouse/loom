"""The shared copies of a namespace at a past record time, without a store: the rules
that judge each key, what the coverage says of them, and the erasure fence."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.past_time import Gap, Instants, build_coverage, kind_coverage, record_bound_ns
from server.erasure.app import ledger_reads
from server.memory.app import past_time as reads
from server.memory.app.past_time import SharedCopy, SharedSet, judge_shared
from server.memory.store.past_time import SharedKey
from server.memory.store.rows import version_time

K = 500


def _key(
    key: str,
    at_k: int,
    newest: int,
    *,
    retired_at_k: bool = False,
    retired_now: bool = False,
    next_after: int = 0,
    first: int = 100,
) -> SharedKey:
    return SharedKey(key, at_k, retired_at_k, newest, retired_now, next_after, first)


def test_a_copy_is_served_as_current_changed_or_demoted_since() -> None:
    """The version at the bound is served, marked by what the newest row says."""
    keys = [
        _key("same", 300, 300),
        _key("edited", 300, 700, next_after=600),
        _key("demoted", 300, 700, retired_now=True, next_after=700),
    ]
    heads = {"same": (300, False), "edited": (700, False), "demoted": (700, True)}
    judged = judge_shared(keys, heads, K)
    assert judged.copies == {
        "same": SharedCopy("same", 300, "current", None),
        "edited": SharedCopy("edited", 300, "changed", version_time(600)),
        "demoted": SharedCopy("demoted", 300, "deleted", version_time(700)),
    }
    assert (judged.oldest, judged.gaps()) == (100, [])


def test_a_key_not_shared_at_the_bound_is_absent() -> None:
    """A key first promoted after the bound, and one whose row at the bound is a
    demote's, are not served and not counted."""
    keys = [
        _key("later", 0, 700, next_after=700),
        _key("retired", 400, 400, retired_at_k=True, retired_now=True),
    ]
    judged = judge_shared(keys, {"later": (700, False), "retired": (400, True)}, K)
    assert judged.copies == {} and judged.gaps() == []


def test_the_head_check_drops_a_copy_removed_in_place_and_counts_one_still_arriving() -> None:
    """A key with no current row, one whose current row is retired where the history's
    newest is not, and one whose current row is below the history's newest are absent
    and uncounted; a current row above the history's newest is `pending`. Fails when
    the current row is not compared with the history's newest: each is then served."""
    keys = [_key(name, 300, 300) for name in ("deleted", "stamped", "behind", "arriving")]
    heads = {"stamped": (300, True), "behind": (200, False), "arriving": (900, False)}
    judged = judge_shared(keys, heads, K)
    assert judged.copies == {}
    assert judged.gaps() == [Gap(kind="shared", reason="pending", count=1)]


def test_a_time_before_the_history_serves_nothing() -> None:
    """Below the history's first row no copy is served and the whole kind is the gap;
    so is an empty history beside a live copy, and not beside a retired one."""
    early = judge_shared([_key("k", 0, 300, first=300)], {"k": (300, False)}, 200)
    assert early == SharedSet(oldest=300, before_history=True)
    assert early.gaps() == [Gap(kind="shared", reason="before_retained_history")]
    assert judge_shared([], {"k": (300, False)}, K) == SharedSet(before_history=True)
    assert judge_shared([], {"k": (300, True)}, K) == SharedSet()
    assert judge_shared([], {}, K) == SharedSet()


def test_a_live_copy_the_history_does_not_hold_is_counted() -> None:
    """A live copy with no row in the history is counted, never served: as written
    before the history began when its version is at or below the bound, else as still
    arriving. A retired one is not counted."""
    keys = [_key("held", 300, 300)]
    heads = {
        "held": (300, False),
        "before": (50, False),
        "also-before": (K, False),
        "after": (900, False),
        "retired": (50, True),
    }
    judged = judge_shared(keys, heads, K)
    assert list(judged.copies) == ["held"]
    assert judged.gaps() == [
        Gap(kind="shared", reason="before_retained_history", count=2),
        Gap(kind="shared", reason="pending", count=1),
    ]


def _sentence(shared: SharedSet) -> str:
    at = datetime(2026, 3, 4, 10, tzinfo=UTC)
    block = build_coverage(
        Instants("record", record_bound_ns(at), settled=True),
        namespace="team-a",
        kinds=[kind_coverage("memory"), shared.kind()],
        gaps=shared.gaps(),
        todays=[],
        retention_days=None,
        searched=True,
    )
    return block.summary


def test_the_sentence_says_what_the_answer_holds_of_shared_copies() -> None:
    """The sentence states the shared copies after the memory: complete from where
    their history starts, or each gap with its count. Fails when a gap of the shared
    copies is stated as a gap of the memory."""
    oldest = 1_762_072_200_000_000_000  # 2025-11-02 08:30 UTC
    assert "Shared copies: complete from 2025-11-02." in _sentence(SharedSet(oldest=oldest))
    counted = _sentence(SharedSet(oldest=oldest, predate=3, pending=1))
    assert "Shared copies: 3 predate retained history; 1 is still arriving." in counted
    assert ": complete." in counted.split("Shared copies")[0]
    one = _sentence(SharedSet(oldest=oldest, predate=1, pending=2))
    assert "Shared copies: 1 predates retained history; 2 are still arriving." in one
    early = _sentence(SharedSet(oldest=oldest, before_history=True))
    assert "Shared copies: " in early and "which starts 2025-11-02" in early
    assert "Shared copies: complete." in _sentence(SharedSet())


async def test_a_ledger_that_cannot_be_read_fails_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fence refuses when the ledger read fails: no shared copy is served on an
    unread ledger. Fails when the fence answers `False` for a failed read."""

    async def _down(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        raise ConnectionError("ledger down")

    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _down)
    with pytest.raises(ConnectionError):
        await reads.shared_fenced("o", "n", 1_700_000_000)


@pytest.mark.parametrize(
    ("scope_type", "scope_value", "fenced"),
    [("user_id", "anyone", True), ("namespace", "n", True), ("namespace", "other", False)],
)
async def test_any_erasure_that_may_reach_the_namespace_fences_its_shared_copies(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str, fenced: bool
) -> None:
    """A user's erasure fences every shared copy of a namespace it may reach, whoever
    the copy was promoted from; another namespace's erasure does not."""

    async def _rows(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"scope_type": scope_type, "scope_value": scope_value}]

    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _rows)
    assert await reads.shared_fenced("o", "n", 1_700_000_000) is fenced
