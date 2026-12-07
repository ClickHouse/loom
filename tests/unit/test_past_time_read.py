"""The read of memory at another time: the head check, the retention window, the item
fields, and that a store that fails fails the request with no partial answer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.past_time import Instants
from server.memory.app import past_time
from server.memory.store.past_time import Head, KeyBounds

NOW = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)
KEY = ("a", "-", "-", "k")


def _ns(at: datetime) -> int:
    return int(at.timestamp()) * 1_000_000_000


def _head(version: int, *, created: datetime = NOW - timedelta(days=1), **kw: Any) -> Head:
    return Head(
        version=version,
        tombstoned_at=kw.get("tombstoned_at"),
        expires_at=kw.get("expires_at"),
        created_at=created,
    )


def _bounds(newest: int, **kw: Any) -> KeyBounds:
    fields: dict[str, Any] = {
        "oldest": kw.pop("oldest", newest),
        "newest": newest,
        "last_delete": None,
        "next_above": None,
        "anonymized_through": None,
        "high": False,
        "first_write": NOW - timedelta(days=1),
        "newest_sha256": "abc",
        "newest_status": "active",
    }
    return KeyBounds(**{**fields, **kw})


INSTANTS = Instants(clock="record", record_ns=_ns(NOW - timedelta(hours=2)))


# ------------------------------------------------------------------ the head check


def test_no_head_serves_no_history() -> None:
    assert past_time.head_verdict(None, _bounds(5), None, NOW) == "drop"


def test_a_head_above_the_history_is_pending() -> None:
    assert past_time.head_verdict(_head(9), _bounds(5), None, NOW) == "pending"
    assert past_time.head_verdict(_head(9), None, None, NOW) == "pending"
    assert past_time.head_verdict(_head(5), _bounds(5), None, NOW) == "serve"


def test_a_head_deleted_where_the_history_is_not_drops_the_key() -> None:
    """An erasure that stamps the head in place writes no history row; a delete does."""
    stamped = _head(5, tombstoned_at=NOW)
    assert past_time.head_verdict(stamped, _bounds(5), None, NOW) == "drop"
    assert past_time.head_verdict(stamped, _bounds(5, last_delete=5), None, NOW) == "serve"


def test_the_window_is_tested_before_a_history_that_lags() -> None:
    """A head its writer keeps with a later expiry, past the window, answers
    `not_retained` and never `pending`, whatever the history holds."""
    window = past_time.Window(days=30, may_have_removed=True)
    old = NOW - timedelta(days=60)
    kept = _head(9, created=old, expires_at=NOW + timedelta(days=90))
    assert past_time.head_verdict(kept, _bounds(5), window, NOW) == "not_retained"
    assert past_time.head_verdict(_head(9, created=old), None, window, NOW) == "not_retained"
    fresh = _head(5, created=NOW - timedelta(days=2))
    assert past_time.head_verdict(fresh, _bounds(5), window, NOW) == "serve"


@pytest.mark.parametrize(
    ("created_days", "expires_days", "due"),
    [
        (60, None, True),  # created before the window
        (2, None, False),
        (2, -40, True),  # the head's own expression: expiry plus the window has passed
        (2, 30, False),
        (60, 90, True),  # the versions of this life have left, whatever the head's expiry
    ],
)
def test_window_due(created_days: int, expires_days: int | None, due: bool) -> None:
    head = _head(
        1,
        created=NOW - timedelta(days=created_days),
        expires_at=None if expires_days is None else NOW + timedelta(days=expires_days),
    )
    window = past_time.Window(days=30, may_have_removed=False)
    assert past_time.window_due(head, window, NOW) is due
    assert past_time.window_due(head, None, NOW) is False


# ------------------------------------------------------------------ the item fields


def test_since_ignores_touch_and_reemit() -> None:
    """A newer version with the same content and status (a touch, a verification, an
    entity re-emit) is not a change; a delete above the version is."""
    row = SimpleNamespace(version=5, content_sha256="abc", status="active")
    assert past_time._since(row, _bounds(9)) == "current"  # type: ignore[arg-type]
    assert past_time._since(row, _bounds(9, newest_sha256="other")) == "changed"  # type: ignore[arg-type]
    assert past_time._since(row, _bounds(9, newest_status="superseded")) == "changed"  # type: ignore[arg-type]
    assert past_time._since(row, _bounds(9, last_delete=7)) == "deleted"  # type: ignore[arg-type]
    assert past_time._since(row, _bounds(9, last_delete=3)) == "current"  # type: ignore[arg-type]


def _judge(bounds: KeyBounds | None, head: Head | None, **kw: Any) -> past_time.KeyAnswer:
    return past_time.judge(
        KEY,
        [],
        bounds,
        head,
        kw.pop("instants", INSTANTS),
        window=kw.pop("window", None),
        fence=kw.pop("fence", past_time.Fence()),
        stated_dates_only=False,
        now=NOW,
    )


def test_coverage_is_the_same_for_an_absent_and_a_dropped_key() -> None:
    """A key that never existed, a key with no head and a key an erasure may reach
    answer alike: the same verdict and the same coverage."""
    absent = _judge(None, None)
    no_head = _judge(_bounds(5), None)
    fenced = _judge(_bounds(5), _head(5), fence=past_time.Fence(whole=True))
    stamped = _judge(_bounds(5), _head(5, tombstoned_at=NOW))
    for answer in (no_head, fenced, stamped):
        assert answer == absent
    coverages = [
        past_time._coverage(INSTANTS, "ns", [a], retained_from=1, window=None)
        for a in (absent, no_head, fenced, stamped)
    ]
    assert all(c == coverages[0] for c in coverages)
    assert coverages[0].complete is True and absent.verdict == "no_recorded_assertion"


def test_an_unsettled_instant_answers_pending_for_an_absent_and_a_dropped_key() -> None:
    unsettled = Instants(clock="record", record_ns=_ns(NOW), settled=False)
    absent = _judge(None, None, instants=unsettled)
    no_head = _judge(_bounds(5), None, instants=unsettled)
    assert absent == no_head and absent.verdict == "pending"
    coverage = past_time._coverage(unsettled, "ns", [absent], retained_from=0, window=None)
    assert [g.reason for g in coverage.gaps] == ["pending"] and coverage.complete is False


def test_a_fenced_user_drops_their_keys_and_what_a_consolidation_wrote() -> None:
    fence = past_time.Fence(users=frozenset({"alice"}))
    assert fence.drops([], ("a", "Alice", "-", "k")) is True
    assert fence.drops([], KEY) is False
    merged = SimpleNamespace(user_id="-", tags=["consolidated"])
    assert fence.drops([merged], KEY) is True  # type: ignore[list-item]
    assert past_time.Fence().drops([merged], KEY) is False  # type: ignore[list-item]


def test_a_namespace_older_than_its_window_lists_the_window() -> None:
    answer = _judge(None, None)
    old = past_time.Window(days=30, may_have_removed=True)
    young = past_time.Window(days=30, may_have_removed=False)
    listed = past_time._coverage(INSTANTS, "ns", [answer], retained_from=0, window=old)
    assert [g.reason for g in listed.gaps] == ["retention_window"]
    assert listed.retention_days == 30
    clean = past_time._coverage(INSTANTS, "ns", [answer], retained_from=0, window=young)
    assert clean.gaps == [] and clean.retention_days == 30


# ------------------------------------------------------------------ failing stores


class _Down(RuntimeError):
    pass


def _stub(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    from server.erasure.app import ledger_reads
    from server.memory.app.search import pg_validation

    async def _fail(*_a: Any, **_k: Any) -> Any:
        raise _Down(failing)

    def _ok(value: Any) -> Any:
        async def _answer(*_a: Any, **_k: Any) -> Any:
            return value

        return _answer

    stubs: dict[str, tuple[Any, str, Any]] = {
        "admit": (pg_validation, "admit", False),
        "versions_at": (past_time.store, "versions_at", {}),
        "key_bounds": (past_time.store, "key_bounds", {}),
        "heads": (past_time.store, "heads", {}),
        "holders_at": (past_time.store, "holders_at", {}),
        "earliest": (past_time.history_store, "earliest_version_in_namespace", 0),
        "window": (past_time, "_window", None),
        "ledger": (ledger_reads, "unfinished_reaching", []),
        "refusals": (past_time.refusal_store, "refused_values", False),
    }
    for name, (owner, attr, value) in stubs.items():
        monkeypatch.setattr(owner, attr, _fail if name == failing else _ok(value))


@pytest.mark.parametrize(
    "failing", ["admit", "versions_at", "key_bounds", "heads", "earliest", "window", "ledger"]
)
async def test_a_failing_statement_fails_the_request(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Each statement of the read, the barrier and the erasure ledger included, fails
    the request when it fails: no answer is built from the ones that succeeded."""
    _stub(monkeypatch, failing)
    with pytest.raises(_Down, match=failing):
        await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)


async def test_the_read_answers_when_every_statement_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(monkeypatch, "none")
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k", "k"], INSTANTS)
    assert list(read.answers) == ["k"]
    assert read.answers["k"].verdict == "no_recorded_assertion"
    assert read.coverage.namespace == "ns" and read.coverage.todays == ["access"]
