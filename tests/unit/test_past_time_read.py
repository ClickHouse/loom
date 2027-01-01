"""The read of memory at another time: the head check, the retention window, the item
fields, and that a store that fails fails the request with no partial answer."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.label_scope import LabelScope
from server.core.past_time import Instants, bound_time, record_bound_ns
from server.memory.app import past_time
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.past_time import list_served_statuses
from server.memory.store.history import HistoryVersion
from server.memory.store.past_time import Head, HiddenKey, KeyBounds, Registration
from server.memory.store.rows import MemoryRow, version_time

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
        status=kw.get("status", "active"),
    )


def _bounds(newest: int, **kw: Any) -> KeyBounds:
    fields: dict[str, Any] = {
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


def _named(by_key: dict[Any, Any]) -> dict[Any, Any]:
    """`by_key` as `bounds_and_heads` answers it: each key under the namespace alone
    (`store.ByName`)."""
    return {key: {"ns": value} for key, value in by_key.items()}


INSTANTS = Instants(clock="record", record_ns=_ns(NOW - timedelta(hours=2)))
_BEFORE = "before_retained_history"
# The store's own functions, for a test that counts the statements they send.
_LEDGER_AND_SIZES = past_time.store.ledger_and_sizes
_REFUSED_SIZED = past_time.refusal_store.refused_sized
_HEADS_BEHIND = past_time.store.heads_behind


@pytest.fixture(autouse=True)
def _every_head_has_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scopes these tests stub hold a history row of every head. A test of a head
    the history holds no row of sets its own heads."""

    async def _none(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(past_time.store, "heads_behind", _none)


# ------------------------------------------------------------------ the head check


def test_no_head_serves_no_history() -> None:
    assert past_time.head_verdict(None, _bounds(5), None, NOW) == "drop"


def test_a_head_above_the_history_is_pending() -> None:
    assert past_time.head_verdict(_head(9), _bounds(5), None, NOW) == "pending"
    assert past_time.head_verdict(_head(9), None, None, NOW) == "pending"
    assert past_time.head_verdict(_head(5), _bounds(5), None, NOW) == "serve"


def test_a_head_deleted_where_the_history_is_not_drops_the_key() -> None:
    """An erasure that stamps the head in place writes no history row; a delete does.
    The stamp is tested before the lag: a stamped head whose history is behind, or holds
    no row of the key (a finished erasure removed them), drops the key and never answers
    `pending`."""
    stamped = _head(5, tombstoned_at=NOW)
    assert past_time.head_verdict(stamped, _bounds(5), None, NOW) == "drop"
    assert past_time.head_verdict(stamped, _bounds(5, last_delete=5), None, NOW) == "serve"
    assert past_time.head_verdict(stamped, None, None, NOW) == "drop"
    above = _head(9, tombstoned_at=NOW)
    assert past_time.head_verdict(above, _bounds(5), None, NOW) == "drop"
    # A delete below the head is another life's: it does not account for the stamp.
    assert past_time.head_verdict(above, _bounds(5, last_delete=5), None, NOW) == "drop"
    for bounds in (None, _bounds(5)):
        assert _judge(bounds, above) == _judge(None, None)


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
        (2, -40, True),  # the head's own expression: its expiry has passed
        (2, -1, True),  # an expiry one day past, inside the window, removes the head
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


def _row(version: int, **cols: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": "00000000-0000-0000-0000-00000000000a",
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": "v",
        "content_sha256": "abc",
        "version": version,
        "confidence": 1.0,
        "pinned": False,
        "expires_at": None,
        "created_at": (NOW - timedelta(days=1)).replace(tzinfo=None),
    }
    return MemoryRow(**{**base, **cols})


def _judge(bounds: KeyBounds | None, head: Head | None, **kw: Any) -> past_time.KeyAnswer:
    return past_time.judge(
        KEY,
        kw.pop("rows", []),
        bounds,
        head,
        kw.pop("instants", INSTANTS),
        window=kw.pop("window", None),
        fence=kw.pop("fence", past_time.Fence()),
        label=kw.pop("label", LabelScope(targets=("ns",))),
        stated_dates_only=kw.pop("stated_dates_only", False),
        now=NOW,
    )


# A removal entry that lapsed for the reader: the scope leaves out the versions that carry it.
_ENTRY = "finance#0:default_label"
_HIDING = LabelScope(targets=("ns",), unheld={"ns": (_ENTRY,)})


@pytest.mark.parametrize("deleted", [False, True])
def test_a_version_the_scope_leaves_out_hides_the_key_where_it_decides(deleted: bool) -> None:
    """Three versions of a key, the middle one carrying an entry the reader does not hold:
    where the middle one decides, the key answers as one that never existed, or as the
    delete it is, and never with the version below it. Below it the older version answers,
    above it the newer one, and a read of its exact version answers as one never written.
    A reader who holds the entry reads the middle version. Fails when a hidden version
    gives its place to the one below it."""
    v1, v2, v3 = (_ns(NOW - timedelta(hours=h)) for h in (5, 4, 3))
    middle: dict[str, Any] = {"value": "B", "reach_removed": [_ENTRY]}
    if deleted:
        middle["tombstoned_at"] = (NOW - timedelta(hours=4)).replace(tzinfo=None)
    rows = [_row(v3, value="C"), _row(v2, **middle), _row(v1, value="A")]
    bounds = _bounds(v3, last_delete=v2 if deleted else None)

    def at(hours: float, label: LabelScope = _HIDING, **kw: Any) -> past_time.KeyAnswer:
        instants = Instants(clock="record", record_ns=_ns(NOW - timedelta(hours=hours)), **kw)
        return _judge(bounds, _head(v3), rows=rows, instants=instants, label=label)

    def never(hours: float, **kw: Any) -> past_time.KeyAnswer:
        instants = Instants(clock="record", record_ns=_ns(NOW - timedelta(hours=hours)), **kw)
        return _judge(None, None, instants=instants)

    assert at(4.5).serves_value and at(4.5).row is not None and at(4.5).row.value == "A"
    assert at(2).serves_value and at(2).row is not None and at(2).row.value == "C"
    hidden = at(3.5)
    assert hidden.row is None and not hidden.serves_value
    if deleted:
        assert hidden == at(3.5, LabelScope(targets=("ns",)))
    else:
        assert hidden == never(3.5)
        held = at(3.5, LabelScope(targets=("ns",)))
        assert held.row is not None and held.row.value == "B"
    exact = at(4, version=v2)
    assert not exact.found and exact.decision == never(4, version=v2).decision
    assert at(4, LabelScope(targets=("ns",)), version=v2).found is not deleted


def test_a_hidden_version_withheld_for_its_unstated_start_reads_as_missing() -> None:
    """A read about a world time that asks for stated starts withholds a deciding version
    whose start is not stated. When the scope hides that version, the key answers as one
    that never existed and is not counted as a key whose date is not stated. Fails when the
    withheld version escapes the label check because no row decided."""
    v1, v2, v3 = (_ns(NOW - timedelta(hours=h)) for h in (5, 4, 3))
    stated = (NOW - timedelta(days=3)).replace(tzinfo=None)
    rows = [
        _row(v3, value="C", valid_at=(NOW - timedelta(hours=1)).replace(tzinfo=None)),
        _row(v2, value="B", reach_removed=[_ENTRY]),
        _row(v1, value="A", valid_at=stated),
    ]
    instants = Instants(clock="both", record_ns=v3, world=NOW - timedelta(hours=2))

    def at(label: LabelScope) -> past_time.KeyAnswer:
        return _judge(
            _bounds(v3),
            _head(v3),
            rows=rows,
            instants=instants,
            label=label,
            stated_dates_only=True,
        )

    held = at(LabelScope(targets=("ns",)))
    assert held.row is None and held.decision.date_not_stated
    hidden = at(_HIDING)
    assert hidden == _judge(None, None, instants=instants)
    assert not hidden.decision.date_not_stated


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
        past_time._coverage(INSTANTS, "ns", [a], history=past_time.HistoryStart(), window=None)
        for a in (absent, no_head, fenced, stamped)
    ]
    assert all(c == coverages[0] for c in coverages)
    assert coverages[0].complete is True and absent.verdict == "no_recorded_assertion"


def test_a_high_key_past_its_expiry_answers_as_a_key_that_never_existed() -> None:
    """A `high` row's expiry is its retention: a read at a record time before the expiry
    serves nothing of it, where a key with another label is judged by the rule."""
    version = INSTANTS.record_ns - 1
    expired = NOW - timedelta(hours=1)  # after the record time asked, before now
    rows = [_row(version, expires_at=expired.replace(tzinfo=None))]
    head = _head(version, expires_at=expired)
    vault = _judge(_bounds(version, high=True), head, rows=rows)
    assert vault == _judge(None, None)
    assert vault.found is False and vault.row is None and vault.high is False
    plain = _judge(_bounds(version), head, rows=rows)
    assert plain.verdict == "value" and plain.row is rows[0] and plain.since == "current"
    # A `high` key whose expiry has not passed is served.
    kept = _head(version, expires_at=NOW + timedelta(hours=1))
    assert _judge(_bounds(version, high=True), kept, rows=rows[:1]).verdict == "value"


def test_an_unsettled_instant_answers_pending_for_an_absent_and_a_dropped_key() -> None:
    unsettled = Instants(clock="record", record_ns=_ns(NOW), settled=False)
    absent = _judge(None, None, instants=unsettled)
    no_head = _judge(_bounds(5), None, instants=unsettled)
    assert absent == no_head and absent.verdict == "pending"
    coverage = past_time._coverage(
        unsettled, "ns", [absent], history=past_time.HistoryStart(), window=None
    )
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
    listed = past_time._coverage(
        INSTANTS, "ns", [answer], history=past_time.HistoryStart(), window=old
    )
    assert [g.reason for g in listed.gaps] == ["retention_window"]
    assert listed.retention_days == 30
    clean = past_time._coverage(
        INSTANTS, "ns", [answer], history=past_time.HistoryStart(), window=young
    )
    assert clean.gaps == [] and clean.retention_days == 30


@pytest.mark.parametrize("below_a_full_page", [1, 0])
def test_a_full_page_of_a_life_the_window_removed_answers_not_retained(
    below_a_full_page: int,
) -> None:
    """A key deleted and written again holds an earlier life the window has removed. A
    read at a record time inside it answers `not_retained` whether that life fills the
    page of versions read or falls one short: no version below the page can answer, so
    the answer was not cut."""
    from server.memory.store import past_time as store

    old = NOW - timedelta(days=60)
    alive = NOW - timedelta(days=5)
    head = _head(_ns(alive), created=alive)
    count = store.VERSIONS_PER_KEY - below_a_full_page
    rows = [_row(_ns(old) + i, created_at=old.replace(tzinfo=None)) for i in range(count)]
    rows.reverse()  # newest first, as the statement returns them
    answer = _judge(
        _bounds(head.version, first_write=old),
        head,
        rows=rows,
        instants=Instants(clock="record", record_ns=_ns(NOW - timedelta(days=45))),
        window=past_time.Window(days=30, may_have_removed=True),
    )
    assert (answer.verdict, answer.gaps) == ("not_retained", frozenset())


def test_a_full_page_the_window_keeps_is_still_cut() -> None:
    """A full page whose oldest version the window keeps may have versions below it:
    an answer that finds none in the page says it was cut."""
    from server.memory.store import past_time as store

    born = NOW - timedelta(days=5)
    version = _ns(NOW - timedelta(days=1))
    world = Instants(
        clock="world", record_ns=version + store.VERSIONS_PER_KEY, world=NOW - timedelta(days=90)
    )
    rows = [
        _row(version + i, created_at=born.replace(tzinfo=None), valid_at=NOW.replace(tzinfo=None))
        for i in reversed(range(store.VERSIONS_PER_KEY))
    ]
    newest = rows[0].version
    answer = _judge(
        _bounds(newest, first_write=born),
        _head(newest, created=born),
        rows=rows,
        instants=world,
        window=past_time.Window(days=30, may_have_removed=False),
    )
    assert "cut" in answer.gaps and answer.row is None


@pytest.mark.parametrize(
    ("row", "may_have_removed"),
    [
        (None, True),  # never registered: no registration time to compare
        (Registration(0, NOW - timedelta(days=400)), True),
        (Registration(0, NOW - timedelta(days=3)), False),
    ],
)
def test_a_namespace_with_no_directory_row_is_taken_as_older_than_the_window(
    monkeypatch: pytest.MonkeyPatch, row: Registration | None, may_have_removed: bool
) -> None:
    """Under a global window a namespace that was never registered has no registration
    time, so the answer lists the window: the TTL may have removed keys of it."""
    monkeypatch.setattr(past_time.pg, "enabled", lambda: False)
    monkeypatch.setattr(past_time.settings, "retention_memory_days", 30)
    window = past_time._window(row, NOW)
    assert window == past_time.Window(days=30, may_have_removed=may_have_removed)
    coverage = past_time._coverage(
        INSTANTS, "ns", [], history=past_time.HistoryStart(), window=window
    )
    assert ("retention_window" in [g.reason for g in coverage.gaps]) is may_have_removed
    assert coverage.complete is not may_have_removed


# ------------------------------------------------------------------ a key under two names

# The namespace's derived shadow, and the label set of it the reader reads.
_SHADOW, _SET = "ns~derived", 7
_TWO_NAMES = LabelScope(targets=("ns",), shadows={_SHADOW: (_SET,)})
# A key written under the namespace (text X), then rewritten with a label: the new version
# lands in the shadow (text Y), and the namespace's row is deleted one stamp later.
_V1, _V2 = _ns(NOW - timedelta(hours=5)), _ns(NOW - timedelta(hours=3))
_MOVED = _V2 + 1
_V3 = _ns(NOW - timedelta(hours=2))
# When each was first written: a name's first write, which a bound before it reads as a
# key that name did not hold yet.
_AT5, _AT3, _AT2 = (NOW - timedelta(hours=h) for h in (5, 3, 2))


def _shadowed(version: int, **cols: Any) -> MemoryRow:
    return _row(version, **{"namespace": _SHADOW, "label_set_id": _SET, **cols})


def _two_names(
    rows: list[MemoryRow],
    bounds: dict[str, KeyBounds],
    heads: dict[str, Head],
    hours_ago: float,
) -> past_time.KeyAnswer:
    """What KEY answers at a record bound `hours_ago` over the versions of `rows` held
    then, under the namespace and its shadow."""
    bound = _ns(NOW - timedelta(hours=hours_ago))
    return past_time.judge_names(
        KEY,
        [r for r in rows if r.version <= bound],
        # As a read at another time hands it the bounds (`past_time.bounds_and_heads`).
        past_time._key_wide(bounds, heads),
        heads,
        Instants(clock="record", record_ns=bound),
        window=None,
        fence=past_time.Fence(),
        label=_TWO_NAMES,
        stated_dates_only=False,
        now=NOW,
    )


def _rewritten(**shadow: Any) -> tuple[list[MemoryRow], dict[str, KeyBounds], dict[str, Head]]:
    """The rewrite of `_V1` into the shadow at `_V2`, read at a bound between the two:
    each name's bounds hold its first version above that bound (`next_above`), which is
    readable and of a served status too."""
    gone = (NOW - timedelta(hours=3)).replace(tzinfo=None)
    rows = [
        _row(_V1, value="X", content_sha256="x"),
        _row(_MOVED, value="X", content_sha256="x", tombstoned_at=gone),
        _shadowed(_V2, value="Y", content_sha256="y"),
    ]
    bounds = {
        "ns": _bounds(
            _MOVED, last_delete=_MOVED, next_above=_MOVED, newest_sha256="x", first_write=_AT5
        ),
        _SHADOW: _bounds(
            _V2,
            next_above=_V2,
            next_found_above=_V2,
            next_served_above=_V2,
            newest_sha256="y",
            first_write=_AT3,
            **shadow,
        ),
    }
    heads = {"ns": _head(_MOVED, tombstoned_at=gone), _SHADOW: _head(_V2)}
    return rows, bounds, heads


def test_a_version_moved_by_a_labelled_rewrite_is_changed_when_the_shadow_took_its_place() -> None:
    """Between the write and the rewrite a read serves the first version, superseded where
    the rewrite wrote the shadow's version and `changed`, as today's read serves the
    shadow's. After the rewrite it serves the shadow's version. Fails when the first
    version is dated by its own name alone: the delete the rewrite left there reads it as
    `deleted`, superseded only at that delete."""
    rows, bounds, heads = _rewritten()
    between = _two_names(rows, bounds, heads, 4)
    assert between.row is not None and (between.row.namespace, between.row.value) == ("ns", "X")
    assert (between.since, between.superseded_at) == ("changed", version_time(_V2))
    shadow = replace(
        bounds[_SHADOW], next_above=None, next_found_above=None, next_served_above=None
    )
    after = _two_names(rows, {**bounds, _SHADOW: shadow}, heads, 1)
    assert after.row is not None and (after.row.namespace, after.since) == (_SHADOW, "current")


def test_the_shadows_anonymize_and_high_hold_for_the_version_under_the_namespace() -> None:
    """The shadow's version later expired with `on_expire=anonymize` (at `_V3`) and is
    `high`: a key is one row across its names, so the version written under the
    namespace before the rewrite is redacted and `high` too. A shadow whose head the
    reader may not read adds neither. Fails when each name's facts hold for it alone."""
    rows, bounds, heads = _rewritten(anonymized_through=_V3, high=True)
    between = _two_names(rows, bounds, heads, 4)
    assert between.verdict == "redacted" and between.high and between.sensitivity == "high"
    hidden = _two_names(rows, bounds, {"ns": heads["ns"]}, 4)
    assert hidden.serves_value and not hidden.high
    assert hidden.row is not None and hidden.row.value == "X"


def test_two_live_heads_date_the_older_one_against_the_head_served_today() -> None:
    """The namespace holds a live version and the shadow a later live one, as a rollback
    leaves them: a read by key today serves the shadow's. A read between the two serves
    the namespace's version as `changed`, superseded when the shadow's was written. Fails
    when it is dated by its own name alone, which reads it `current` and never
    superseded."""
    rows = [_row(_V1, value="X", content_sha256="x"), _shadowed(_V3, value="Y", content_sha256="y")]
    bounds = {
        "ns": _bounds(_V1, newest_sha256="x", first_write=_AT5),
        _SHADOW: _bounds(
            _V3,
            next_above=_V3,
            next_found_above=_V3,
            next_served_above=_V3,
            newest_sha256="y",
            first_write=_AT2,
        ),
    }
    heads = {"ns": _head(_V1), _SHADOW: _head(_V3)}
    answer = _two_names(rows, bounds, heads, 4)
    assert answer.row is not None and answer.row.namespace == "ns"
    assert (answer.since, answer.superseded_at) == ("changed", version_time(_V3))


def test_a_version_of_a_served_status_is_picked_before_a_newer_one_of_another() -> None:
    """The namespace's newest version is a duplicate and the shadow's, older, is active:
    the live read serves the active one first (`reads.WILDCARD_KEY_ORDER`), and so does a
    read at a bound. Fails when the newer version is picked whatever its status."""
    rows = [_row(_V3, status="duplicate"), _shadowed(_V2)]
    bounds = {"ns": _bounds(_V3, newest_status="duplicate"), _SHADOW: _bounds(_V2)}
    heads = {"ns": _head(_V3, status="duplicate"), _SHADOW: _head(_V2)}
    answer = _two_names(rows, bounds, heads, 1)
    assert answer.row is not None and (answer.row.namespace, answer.row.version) == (
        _SHADOW,
        _V2,
    )


def _later_in_the_shadow(
    between: MemoryRow,
) -> tuple[list[MemoryRow], dict[str, KeyBounds], dict[str, Head]]:
    """The reader's version under the namespace (`_V1`), `between` in the shadow (`_V2`),
    and the reader's later version there (`_V3`), which a read by key serves today."""
    rows = [_row(_V1, value="X", content_sha256="x"), between, _shadowed(_V3, value="Y")]
    bounds = {
        "ns": _bounds(_V1, newest_sha256="x", first_write=_AT5),
        _SHADOW: _bounds(_V3, first_write=_AT3),
    }
    return rows, bounds, {"ns": _head(_V1), _SHADOW: _head(_V3)}


@pytest.mark.parametrize(
    "between",
    [
        _shadowed(_V2, value="O", content_sha256="o", label_set_id=_SET + 1),
        _shadowed(_V2, value="D", content_sha256="d", status="duplicate"),
    ],
    ids=["another_writers_hidden_version", "a_readable_duplicate"],
)
def test_a_version_is_superseded_where_a_read_by_key_takes_another_name_over(
    between: MemoryRow,
) -> None:
    """Between the reader's version under the namespace and its later version in the
    shadow, the shadow holds another writer's version the reader may not read, or a
    `duplicate` it may read. A read by key serves the namespace's version until the
    reader's shadow version, so read before and after the version between, the
    namespace's version is superseded where the shadow's head was written. Fails when the
    first version above it under the shadow, of any reader and status, supersedes it."""
    rows, bounds, heads = _later_in_the_shadow(between)
    readable = between.label_set_id == _SET
    for hours_ago, above in ((4, _V2), (2.5, _V3)):
        shadow = replace(
            bounds[_SHADOW],
            next_above=above,
            next_found_above=_V2 if readable and above == _V2 else _V3,
            next_served_above=_V3,
        )
        answer = _two_names(rows, {**bounds, _SHADOW: shadow}, heads, hours_ago)
        assert answer.row is not None and (answer.row.namespace, answer.row.version) == ("ns", _V1)
        assert answer.superseded_at == version_time(_V3), hours_ago


def test_a_version_under_todays_name_is_superseded_where_another_name_took_over() -> None:
    """A rollback leaves the namespace's version (`_V1`) and the shadow's later one (`_V2`)
    live, and a later write lands the namespace's `_V3`, which a read by key serves today.
    A read between the first two serves the namespace's version, superseded when the
    shadow's was written: a read by key between that and `_V3` served the shadow's. Fails
    when a version under today's name is dated by that name alone, superseded at `_V3`."""
    rows = [
        _row(_V1, value="X", content_sha256="x"),
        _shadowed(_V2, value="Y", content_sha256="y"),
        _row(_V3, value="Z", content_sha256="z"),
    ]
    bounds = {
        "ns": _bounds(_V3, next_above=_V3, newest_sha256="z", first_write=_AT5),
        _SHADOW: _bounds(
            _V2,
            next_above=_V2,
            next_found_above=_V2,
            next_served_above=_V2,
            newest_sha256="y",
            first_write=_AT3,
        ),
    }
    heads = {"ns": _head(_V3), _SHADOW: _head(_V2)}
    answer = _two_names(rows, bounds, heads, 4)
    assert answer.row is not None and (answer.row.namespace, answer.row.version) == ("ns", _V1)
    assert (answer.since, answer.superseded_at) == ("changed", version_time(_V2))
    between = _two_names(rows, bounds, heads, 2.5)
    assert between.row is not None and (between.row.namespace, between.row.version) == (
        _SHADOW,
        _V2,
    )


def _high_expired_in_the_shadow() -> tuple[list[MemoryRow], dict[str, KeyBounds], dict[str, Head]]:
    """A `high` key: the namespace's live head (`_V1`), and the shadow's newer head (`_V3`),
    past its own expiry and not yet swept."""
    expired = NOW - timedelta(minutes=30)
    rows = [
        _row(_V1, value="X", sensitivity="high"),
        _shadowed(_V3, value="Y", sensitivity="high", expires_at=expired.replace(tzinfo=None)),
    ]
    bounds = {
        "ns": _bounds(_V1, high=True, first_write=_AT5),
        _SHADOW: _bounds(_V3, high=True, first_write=_AT2),
    }
    heads = {"ns": _head(_V1), _SHADOW: _head(_V3, expires_at=expired)}
    return rows, bounds, heads


async def test_a_high_key_whose_newest_head_expired_reads_by_its_live_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live read leaves out a head past its own expiry, so it serves the namespace's
    head; the shadow's name drops the key, being `high` past that head's expiry. A read by
    key serves the namespace's version, and `memory.history` lists it and the key's life.
    Fails when the head a read by key serves today is picked among expired heads too: the
    shadow's then decides, and the history hides the key."""
    rows, bounds, heads = _high_expired_in_the_shadow()
    answer = _two_names(rows, bounds, heads, 0.25)
    assert answer.row is not None and (answer.row.namespace, answer.row.version) == ("ns", _V1)
    listed = [_listed(_V1, value="X", sensitivity="high")]
    guard, _ = await _guard_by_name(monkeypatch, listed, bounds, heads)
    assert not guard.hides(listed[0])
    assert KEY in await past_time.served_lives("o", "ns", [KEY], 0)


async def test_a_high_key_past_the_expiry_of_the_head_it_is_judged_by_answers_nowhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `high` key its writer deleted under the namespace (`_MOVED`) and wrote again in
    the shadow, with an expiry now passed. No head is live, so the key is judged by the
    shadow's, the one a read by key picks with deleted and expired heads read, whose name
    drops the key: its expiry is the key's retention, as for a key held under one name. A
    read at a bound where the namespace's version was live answers as one that never
    existed, and `memory.history` lists neither the version nor the key's life. Fails when
    the other name's answer is served past that drop."""
    expired = NOW - timedelta(minutes=30)
    rows = [
        _row(_V1, value="X", sensitivity="high"),
        _row(_MOVED, value="X", sensitivity="high", tombstoned_at=NOW.replace(tzinfo=None)),
        _shadowed(_V3, value="Y", sensitivity="high", expires_at=expired.replace(tzinfo=None)),
    ]
    bounds = {
        "ns": _bounds(_MOVED, last_delete=_MOVED, high=True, first_write=_AT5),
        _SHADOW: _bounds(_V3, high=True, first_write=_AT2),
    }
    heads = {
        "ns": _head(_MOVED, tombstoned_at=NOW),
        _SHADOW: _head(_V3, expires_at=expired),
    }
    answer = _two_names(rows, bounds, heads, 4)
    assert answer.row is None and answer.dropped
    listed = [_listed(_V1, value="X", sensitivity="high")]
    guard, _ = await _guard_by_name(monkeypatch, listed, bounds, heads)
    assert guard.hides(listed[0])
    assert KEY not in await past_time.served_lives("o", "ns", [KEY], 0)


def test_a_key_whose_served_head_its_name_drops_is_held_under_no_name() -> None:
    """No head of the key is live: the namespace's is its writer's delete, which the head
    check serves, and the shadow's is `high` and past its own expiry, which it drops. A
    read by key judges the key by the shadow's head, the one it picks, so the key answers
    as one that never existed, and `held_by_name` drops it before any version is read for
    it. Fails when a key is held while any name's head passes the check."""
    expired = NOW - timedelta(minutes=30)
    bounds = {
        "ns": _bounds(_MOVED, last_delete=_MOVED, high=True, first_write=_AT5),
        _SHADOW: _bounds(_V3, high=True, first_write=_AT2),
    }
    heads = {"ns": _head(_MOVED, tombstoned_at=NOW), _SHADOW: _head(_V3, expires_at=expired)}
    assert past_time.head_verdict(heads["ns"], bounds["ns"], None, NOW) == "serve"
    assert not past_time.held_by_name(heads, bounds, None, NOW)
    assert past_time.held_by_name({"ns": heads["ns"]}, bounds, None, NOW)


# A key a list reads for a hidden deciding version (`store.HiddenKey`), at a record bound
# two hours ago: versions three to six hours ago, before it, and the heads today after it.
_PICK_BOUND = _ns(NOW - timedelta(hours=2))
_H6, _H5, _H4, _H3 = (_ns(NOW - timedelta(hours=h)) for h in (6, 5, 4, 3))
_TODAY_NS, _TODAY_SHADOW = _ns(NOW - timedelta(hours=1)), _ns(NOW - timedelta(minutes=50))
# A reader of the shadow's set `_SET` who lacks `_ENTRY`: a namespace version that carries
# the entry, or a shadow version of another set, is hidden.
_PICKING = LabelScope(targets=("ns",), shadows={_SHADOW: (_SET,)}, unheld={"ns": (_ENTRY,)})
_MONTH = past_time.Window(days=30, may_have_removed=False)
# A world time at the bound, an expiry at or before the bound, one after it that has
# passed, and a life's first write the window has removed.
_PICK_WORLD = NOW - timedelta(hours=2)
_EXPIRED = (NOW - timedelta(hours=3)).replace(tzinfo=None)
_GONE = (NOW - timedelta(minutes=30)).replace(tzinfo=None)
_AGED = (NOW - timedelta(days=60)).replace(tzinfo=None)


def _hidden_row(version: int, **cols: Any) -> MemoryRow:
    return _row(version, reach_removed=[_ENTRY], **cols)


def _deleted(version: int) -> dict[str, Any]:
    return {"tombstoned_at": bound_time(version).replace(tzinfo=None)}


# A head today of each kind the check answers, with the bounds of its name: one it serves,
# one past its own expiry, which the window removes, one the history lacks, of a status a
# read by key serves another name's head before, and one an erasure stamped, which it drops.
def _serves(version: int, **bounds: Any) -> tuple[Head, KeyBounds]:
    return _head(version), _bounds(version, **bounds)


def _expired(version: int) -> tuple[Head, KeyBounds]:
    return _head(version, expires_at=_GONE), _bounds(version)


def _lacked(version: int, held: int) -> tuple[Head, KeyBounds]:
    return _head(version, status="superseded"), _bounds(held)


def _stamped(version: int) -> tuple[Head, KeyBounds]:
    return _head(version, tombstoned_at=_GONE), _bounds(version)


# Under each name: its versions at or below the bound, its head today with its bounds, and
# the figures the heads statement returns of it (`store.past_time._decides`): its newest
# version at or below the bound the reader reads, 2, 1 or 0 for a deciding version the
# reader reads and the list's rule finds, one the reader may not read, or neither, and the
# deciding version where the reader reads it, 0 otherwise.
type _Name = tuple[tuple[MemoryRow, ...], tuple[Head, KeyBounds], int, int, int]

# The rule `memory.list` judges the keys it names by, with its default statuses
# (`past_time_list.list_at`), and an end before the world time `_PICK_WORLD`.
_LIST_SERVED = list_served_statuses()
_LIST_RULE = past_time.ReadRule(_LIST_SERVED, _LIST_SERVED, expiry_applies=False)
_ENDED = (NOW - timedelta(minutes=150)).replace(tzinfo=None)
_STATED = (NOW - timedelta(days=2)).replace(tzinfo=None)
# A stated start after the world time `_PICK_WORLD`.
_HOLDS_LATER = (NOW - timedelta(hours=1)).replace(tzinfo=None)

# Each layout: its names, the window, the world time asked, whether the list asks for
# `stated_dates_only`, and the name the list's rule picks.
_PICKS: dict[str, tuple[dict[str, _Name], past_time.Window | None, datetime | None, bool, str]] = {
    "a found version before a newer name the window removes": (
        {
            "ns": ((_row(_H6),), _serves(_TODAY_NS), _H6, 2, _H6),
            _SHADOW: ((_shadowed(_H4),), _expired(_TODAY_SHADOW), _H4, 2, _H4),
        },
        _MONTH,
        None,
        False,
        "ns",
    ),
    "an expired version the list serves before a newer name": (
        {
            "ns": ((_row(_H6, expires_at=_EXPIRED),), _serves(_TODAY_NS), _H6, 2, _H6),
            _SHADOW: ((_shadowed(_H4),), _expired(_TODAY_SHADOW), _H4, 2, _H4),
        },
        _MONTH,
        None,
        False,
        "ns",
    ),
    "a status the list does not serve after a newer name": (
        {
            "ns": ((_row(_H6, status="superseded"),), _serves(_TODAY_NS), _H6, 0, _H6),
            _SHADOW: ((_shadowed(_H4),), _expired(_TODAY_SHADOW), _H4, 2, _H4),
        },
        _MONTH,
        None,
        False,
        _SHADOW,
    ),
    "a status the list does not serve about a world time after a newer name": (
        {
            "ns": ((_row(_H6, status="superseded"),), _serves(_TODAY_NS), _H6, 0, _H6),
            _SHADOW: ((_shadowed(_H4),), _expired(_TODAY_SHADOW), _H4, 2, _H4),
        },
        _MONTH,
        _PICK_WORLD,
        False,
        _SHADOW,
    ),
    "a status the list does not serve before an older name": (
        {
            "ns": ((_row(_H4, status="superseded"),), _serves(_TODAY_NS), _H4, 0, _H4),
            _SHADOW: ((_shadowed(_H6),), _expired(_TODAY_SHADOW), _H6, 2, _H6),
        },
        _MONTH,
        None,
        False,
        "ns",
    ),
    "a version ended by the world time after a newer name": (
        {
            "ns": ((_row(_H6, valid_to=_ENDED),), _serves(_TODAY_NS), _H6, 0, _H6),
            _SHADOW: ((_shadowed(_H4),), _expired(_TODAY_SHADOW), _H4, 2, _H4),
        },
        _MONTH,
        _PICK_WORLD,
        False,
        _SHADOW,
    ),
    "a version with no stated start withheld after a newer name": (
        {
            "ns": ((_row(_H6),), _serves(_TODAY_NS), _H6, 0, _H6),
            _SHADOW: ((_shadowed(_H4),), _expired(_TODAY_SHADOW), _H4, 2, _H4),
        },
        _MONTH,
        None,
        True,
        _SHADOW,
    ),
    "a version with a stated start before a newer name": (
        {
            "ns": ((_row(_H6, valid_at=_STATED),), _serves(_TODAY_NS), _H6, 2, _H6),
            _SHADOW: ((_shadowed(_H4),), _expired(_TODAY_SHADOW), _H4, 2, _H4),
        },
        _MONTH,
        None,
        True,
        "ns",
    ),
    "a redacted version with no stated start before a newer name": (
        {
            "ns": ((_row(_H6, redacted_at=_STATED),), _serves(_TODAY_NS), _H6, 2, _H6),
            _SHADOW: ((_shadowed(_H4),), _expired(_TODAY_SHADOW), _H4, 2, _H4),
        },
        _MONTH,
        None,
        True,
        "ns",
    ),
    "a version the window removed after a newer name": (
        {
            "ns": ((_row(_H6, created_at=_AGED),), _serves(_TODAY_NS), _H6, 0, 0),
            _SHADOW: ((_shadowed(_H4),), _expired(_TODAY_SHADOW), _H4, 2, _H4),
        },
        _MONTH,
        None,
        False,
        _SHADOW,
    ),
    "a version the window removed before an older name": (
        {
            "ns": ((_row(_H4, created_at=_AGED),), _serves(_TODAY_NS), _H4, 0, 0),
            _SHADOW: ((_shadowed(_H6),), _expired(_TODAY_SHADOW), _H6, 2, _H6),
        },
        _MONTH,
        None,
        False,
        "ns",
    ),
    "a hidden deciding version before an older name": (
        {
            "ns": ((_row(_H4), _hidden_row(_H3)), _serves(_TODAY_NS), _H4, 1, 0),
            _SHADOW: ((_shadowed(_H6),), _expired(_TODAY_SHADOW), _H6, 2, _H6),
        },
        _MONTH,
        None,
        False,
        _SHADOW,
    ),
    "a head the check drops before an older name": (
        {
            "ns": ((_row(_H4),), _stamped(_TODAY_NS), _H4, 2, _H4),
            _SHADOW: (
                (_shadowed(_H6), _shadowed(_H5, **_deleted(_H5))),
                _serves(_TODAY_SHADOW, last_delete=_H5),
                _H5,
                0,
                0,
            ),
        },
        None,
        None,
        False,
        _SHADOW,
    ),
    "a deleted version after a newer name the history lacks": (
        {
            "ns": ((_row(_H6), _row(_H5, **_deleted(_H5))), _serves(_TODAY_NS), _H5, 0, 0),
            _SHADOW: ((_shadowed(_H4),), _lacked(_TODAY_SHADOW, _H4), _H4, 2, _H4),
        },
        None,
        None,
        False,
        _SHADOW,
    ),
    "a deleted version before an older name the history lacks": (
        {
            "ns": ((_row(_H6), _row(_H3, **_deleted(_H3))), _serves(_TODAY_NS), _H3, 0, 0),
            _SHADOW: ((_shadowed(_H4),), _lacked(_TODAY_SHADOW, _H4), _H4, 2, _H4),
        },
        None,
        None,
        False,
        "ns",
    ),
    "about a world time a status the list does not serve below a version that holds later": (
        {
            "ns": (
                (_row(_H6, status="superseded"), _row(_H4, valid_at=_HOLDS_LATER)),
                _serves(_TODAY_NS),
                _H4,
                0,
                _H6,
            ),
            _SHADOW: ((_shadowed(_H5),), _expired(_TODAY_SHADOW), _H5, 2, _H5),
        },
        _MONTH,
        _PICK_WORLD,
        False,
        _SHADOW,
    ),
    "about a world time hidden versions that hold later above a delete": (
        {
            "ns": (
                (_row(_H5, **_deleted(_H5)), _hidden_row(_H4, valid_at=_HOLDS_LATER)),
                _serves(_TODAY_NS, last_delete=_H5),
                _H5,
                0,
                0,
            ),
            _SHADOW: ((_shadowed(_H6),), _expired(_TODAY_SHADOW), _H6, 2, _H6),
        },
        _MONTH,
        _PICK_WORLD,
        False,
        "ns",
    ),
    "no version under either name": (
        {
            "ns": ((), _serves(_TODAY_NS, first_write=NOW - timedelta(minutes=90)), 0, 0, 0),
            _SHADOW: ((), _expired(_TODAY_SHADOW), 0, 0, 0),
        },
        _MONTH,
        None,
        False,
        "ns",
    ),
}


@pytest.mark.parametrize("layout", list(_PICKS))
def test_a_lists_hidden_key_ranks_its_names_as_the_list_judges_a_named_key(layout: str) -> None:
    """A list ranks the names of a key it reads for a hidden deciding version from the
    heads statement's figures (`_picked_name`), and judges a key it names by ranking each
    name's answer under its own rule (`_picked`, as `judge_names` does): both pick the
    same name, under a head today the check serves, across a found version before a newer
    name, a version the rule does not find (of a status the list does not serve on either
    clock, ended by the world time, with no stated start under `stated_dates_only`, whose
    life the window removed) in either version order, a version past its expiry and one
    redacted or with a stated start under `stated_dates_only`, which it finds, a hidden
    deciding version or a head the check drops behind a name that answers, a deleted
    version beside a head the history lacks in either order, about a world time a version
    the rule does not serve below one that holds later, which the rule ranks the name by,
    and hidden versions that hold later above a delete, which decide nothing, and no
    version under either name, where the first name in order wins. Fails when the two
    rankings drift apart."""
    names, window, world, stated_dates_only, expected = _PICKS[layout]
    rows = [row for held, *_ in names.values() for row in held]
    heads = {name: judged[0] for name, (_, judged, *_) in names.items()}
    bounds = {name: judged[1] for name, (_, judged, *_) in names.items()}
    instants = Instants(
        clock="record" if world is None else "both", record_ns=_PICK_BOUND, world=world
    )
    # `_picked_name` ranks only where the head served today is one the check serves.
    today = past_time.served_head(heads, NOW)
    assert today is not None
    assert past_time.head_verdict(today[1], bounds[today[0]], window, NOW) == "serve"
    asked: dict[str, Any] = {
        "window": window,
        "fence": past_time.Fence(),
        "label": _PICKING,
        "stated_dates_only": stated_dates_only,
        "now": NOW,
        "rule": _LIST_RULE,
    }

    def judged(name: str) -> past_time.KeyAnswer:
        held = [row for row in rows if row.namespace == name]
        return past_time.judge(KEY, held, bounds[name], heads[name], instants, **asked)

    answers = {name: judged(name) for name in sorted(names)}
    picked = past_time._picked(answers, instants)
    read = next(name for name, answer in answers.items() if answer is picked)
    held = HiddenKey(
        heads,
        bounds,
        {name: at_bound for name, (_, _, at_bound, _, _) in names.items()},
        frozenset(name for name, (*_, decides, _) in names.items() if decides == 2),
        frozenset(name for name, (*_, decides, _) in names.items() if decides == 1),
        {name: decided for name, (*_, decided) in names.items()},
    )
    assert (read, past_time._picked_name(held, window, NOW)) == (expected, expected)
    answer = past_time.judge_names(KEY, rows, bounds, heads, instants, **asked)
    assert answer.verdict == picked.verdict


# ------------------------------------------------------------------ what memory.history lists


def _listed(version: int, **cols: Any) -> HistoryVersion:
    """One version of KEY as `memory.history` reads it."""
    base: dict[str, Any] = {
        "namespace": "ns",
        "memory_id": "00000000-0000-0000-0000-00000000000a",
        "version": version,
        "value": f"text of {version}",
        "agent": "a",
        "source_class": "",
        "created_at": (NOW - timedelta(days=1)).replace(tzinfo=None),
    }
    return HistoryVersion.from_row({**base, **cols})


def _as_read(listed: HistoryVersion) -> MemoryRow:
    """The same version as a read by exact version reads it."""
    return _row(listed.version, created_at=listed.created_at, expires_at=listed.expires_at)


def test_a_delete_records_no_retirement_whatever_its_stamp() -> None:
    """A tombstone records a delete, dated by `tombstoned_at`. A writer that sets the
    tombstone's `invalid_at` to the delete's time draws the stamp after a read, in that
    second or in the next one: `retired_at` decided from the two times answers either
    way for the same kind of row."""
    from server.core.past_time import record_bound_ns
    from server.memory.app.curation import history_row

    deleted = (NOW - timedelta(hours=1)).replace(tzinfo=None)
    guard = past_time.HistoryGuard(KEY[3], frozenset(), {}, frozenset())
    in_the_second = record_bound_ns(deleted) + 400_000_000
    in_the_next = record_bound_ns(deleted + timedelta(seconds=1)) + 5
    stored: dict[str, Any] = {"confidence": 1.0, "source_trace": "", "invalid_at": deleted}
    for stamp in (in_the_second, in_the_next):
        delete = _listed(stamp, tombstoned_at=deleted, **stored)
        assert history_row(delete, guard, readable=set()).retired_at is None
    retired = history_row(_listed(in_the_second, **stored), guard, readable=set())
    assert retired.retired_at == deleted.replace(tzinfo=UTC)


def test_a_rejected_version_carries_its_reason_where_its_text_is_served() -> None:
    """`memory.history` says why a version was rejected. The reason is a reviewer's own
    text and can quote the value, and a redaction rewrites the value and leaves the
    stored reason: a version that is redacted, anonymized by an expiry or withheld as a
    deletion's match carries none. Fails when a rejected version lacks its stored reason,
    when a version of another status or one rejected with none carries one, or when a
    version whose text is not served does."""
    from server.memory.app.curation import history_row

    reason = "the board withdrew the budget"
    stored: dict[str, Any] = {"confidence": 1.0, "source_trace": "", "rejection_reason": reason}
    served = past_time.HistoryGuard(KEY[3], frozenset(), {}, frozenset())
    rejected = _listed(7, status="rejected", **stored)
    assert history_row(rejected, served, readable=set()).rejection_reason == reason
    no_reason = _listed(7, status="rejected", confidence=1.0, source_trace="")
    assert history_row(no_reason, served, readable=set()).rejection_reason is None
    # A version that is not rejected carries none, whatever its row holds.
    assert (
        history_row(_listed(7, status="active", **stored), served, readable=set()).rejection_reason
        is None
    )
    redacted = _listed(7, status="rejected", redacted_at=NOW.replace(tzinfo=None), **stored)
    assert history_row(redacted, served, readable=set()).rejection_reason is None
    refused = replace(served, refused_rows=frozenset({(rejected.memory_id, rejected.version)}))
    anonymized = replace(served, anonymized={("ns", KEY): (rejected.version, None, "expired")})
    for guard in (refused, anonymized):
        row = history_row(rejected, guard, readable=set())
        assert (row.value, row.rejection_reason) == (None, None)


def _exact(version: int) -> Instants:
    return Instants(clock="record", record_ns=version, version=version)


async def _guard(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[HistoryVersion],
    bounds: KeyBounds | None,
    head: Head | None,
    *,
    retention_days: int = 0,
) -> tuple[past_time.HistoryGuard, list[Any]]:
    """The guard of `rows`, all of KEY, over a store that holds `bounds` and `head`,
    with no erasure running and no deletion to match; and the texts it probed."""
    return await _guard_by_name(
        monkeypatch,
        rows,
        {"ns": bounds} if bounds else {},
        {"ns": head} if head else {},
        retention_days=retention_days,
    )


async def _guard_by_name(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[HistoryVersion],
    bounds: dict[str, KeyBounds],
    heads: dict[str, Head],
    *,
    retention_days: int = 0,
) -> tuple[past_time.HistoryGuard, list[Any]]:
    """`_guard` over a store that holds KEY's `bounds` and `heads` under each name."""
    probed: list[Any] = []
    registration = Registration(retention_days, NOW - timedelta(days=400))

    async def _bounds_heads(*_a: Any, **_k: Any) -> Any:
        return ({KEY: bounds} if bounds else {}), ({KEY: heads} if heads else {}), registration

    async def _no_fence(*_a: Any, **_k: Any) -> past_time.Fence:
        return past_time.Fence()

    async def _probe(_ch: Any, _scope: Any, values: list[Any], *, erasure_only: bool) -> list[bool]:
        probed.extend(values)
        return [False] * len(values)

    monkeypatch.setattr(past_time, "utc_now", lambda: NOW)
    monkeypatch.setattr(past_time.pg, "enabled", lambda: False)
    monkeypatch.setattr(past_time.settings, "retention_memory_days", 0)
    monkeypatch.setattr(past_time.store, "bounds_and_heads", _bounds_heads)
    monkeypatch.setattr(past_time, "_fence", _no_fence)
    monkeypatch.setattr(past_time, "get_client", lambda: None)
    monkeypatch.setattr(past_time.refusal_store, "refused_each", _probe)
    return await past_time.history_guard("o", "ns", "k", rows, 0), probed


async def test_the_history_of_a_high_key_past_its_expiry_lists_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read of any version of a `high` key whose head is past its expiry answers as a
    key that never existed, under no retention window too. `memory.history` lists no
    version of it and probes none of its texts. The guard names a key `high` when its
    bounds do, so a listed version of it served without its text carries no people tag:
    fails when the guard names no key `high`, or names one whose bounds are not."""
    version = INSTANTS.record_ns - 1
    expired = NOW - timedelta(hours=1)
    listed = [_listed(version, expires_at=expired.replace(tzinfo=None), sensitivity="high")]
    head = _head(version, expires_at=expired)
    read = _judge(
        _bounds(version, high=True), head, rows=[_as_read(listed[0])], instants=_exact(version)
    )
    assert read == _judge(None, None, instants=_exact(version)) and read.row is None
    guard, probed = await _guard(monkeypatch, listed, _bounds(version, high=True), head)
    assert guard.hides(listed[0]) and probed == []
    assert guard.high_key(listed[0])
    # A key with another label is listed, and so is a `high` key whose expiry is ahead.
    plain, probed = await _guard(monkeypatch, listed, _bounds(version), head)
    assert not plain.hides(listed[0]) and probed == [f"text of {version}"]
    assert not plain.high_key(listed[0])
    ahead = _head(version, expires_at=NOW + timedelta(hours=1))
    kept, _ = await _guard(monkeypatch, listed, _bounds(version, high=True), ahead)
    assert not kept.hides(listed[0]) and kept.high_key(listed[0])


async def test_the_history_of_a_key_behind_its_head_lists_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the history is behind a key's head, a read of a version it holds answers
    `pending` with no text: the version it lacks may withhold the ones below it.
    `memory.history` lists no version of the key and probes none of its texts."""
    listed = [_listed(5)]
    head = _head(9)
    read = _judge(_bounds(5), head, rows=[_as_read(listed[0])], instants=_exact(5))
    assert read.verdict == "pending" and read.row is None
    guard, probed = await _guard(monkeypatch, listed, _bounds(5), head)
    assert guard.hides(listed[0]) and probed == []
    caught_up, probed = await _guard(monkeypatch, listed, _bounds(5), _head(5))
    assert not caught_up.hides(listed[0]) and probed == ["text of 5"]


async def test_the_history_lists_no_name_where_the_head_served_today_is_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace holds a version of the key and its head; the shadow holds a newer
    head the history has not received, which a read by key serves today. A read by key at
    a bound answers that name's `pending` (`past_time.judge_names`), so `memory.history`
    lists no version of the key under either name, probes none of its texts, and the key
    has no life to list. Once the history holds the shadow's head, the namespace's version
    is listed. Fails when only the shadow's name is hidden: the namespace's version is then
    listed with its text, and its head stands for the key's life."""
    listed = [_listed(5)]
    shadow_head = _head(9, created=NOW - timedelta(hours=1))
    heads = {"ns": _head(5), _SHADOW: shadow_head}
    behind = {"ns": _bounds(5), _SHADOW: _bounds(7)}
    guard, probed = await _guard_by_name(monkeypatch, listed, behind, heads)
    assert guard.hides(listed[0]) and probed == []
    assert await past_time.served_lives("o", "ns", [KEY], 0) == {}
    caught_up = {**behind, _SHADOW: _bounds(9)}
    guard, probed = await _guard_by_name(monkeypatch, listed, caught_up, heads)
    assert not guard.hides(listed[0]) and probed == ["text of 5"]
    lives = await past_time.served_lives("o", "ns", [KEY], 0)
    assert lives[KEY].began == shadow_head.created_at


async def test_the_history_redacts_a_version_the_shadows_anonymize_covers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key written under the namespace, rewritten with a label into the shadow, whose
    version there an expiry later anonymized and which is `high`: `memory.history` serves
    the namespace's version with no text, under the expiry's marker, and the key's life is
    anonymized through that version and `high`, as a read of that version answers. A
    reader who may not read the shadow's head is served the text. Fails when the
    namespace's version is judged by its own name's facts alone."""
    _, bounds, heads = _rewritten(anonymized_through=_V3, high=True)
    listed = [_listed(_V1, value="X")]
    guard, probed = await _guard_by_name(monkeypatch, listed, bounds, heads)
    assert guard.withholds(listed[0]) and probed == []
    assert guard.redaction_reason(listed[0]) == ANONYMIZED_REASON
    life = (await past_time.served_lives("o", "ns", [KEY], 0))[KEY]
    assert (life.anonymized_through, life.high) == (_V3, True)
    guard, _ = await _guard_by_name(monkeypatch, listed, bounds, {"ns": heads["ns"]})
    assert not guard.withholds(listed[0])


async def test_the_history_lists_no_version_of_an_earlier_life_the_window_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key deleted and written again holds an earlier life. Once the retention window
    has removed that life, a read of one of its versions serves nothing, and
    `memory.history` lists the versions of the later life alone and probes only their
    texts. With no window every version is listed. Either way the guard names when the
    key's current life began, its head's `created_at`."""
    old, alive = NOW - timedelta(days=60), NOW - timedelta(days=5)
    first, deleted, again = _ns(old), _ns(old) + 5, _ns(alive)
    earlier = old.replace(tzinfo=None)
    listed = [
        _listed(again, created_at=alive.replace(tzinfo=None)),
        _listed(deleted, created_at=earlier, tombstoned_at=earlier, value=""),
        _listed(first, created_at=earlier),
    ]
    bounds = _bounds(again, last_delete=deleted, first_write=old)
    head = _head(again, created=alive)
    window = past_time.Window(days=30, may_have_removed=True)
    rows = [_as_read(r) for r in listed]
    for version, verdict in ((first, "no_recorded_assertion"), (again, "value")):
        held = [r for r in rows if r.version <= version]
        read = _judge(bounds, head, rows=held, instants=_exact(version), window=window)
        assert read.verdict == verdict, version
    guard, probed = await _guard(monkeypatch, listed, bounds, head, retention_days=30)
    assert [guard.hides(r) for r in listed] == [False, True, True]
    assert probed == [f"text of {again}"]
    assert guard.life_began == {("ns", KEY): alive}
    unbounded, probed = await _guard(monkeypatch, listed, bounds, head)
    assert [unbounded.hides(r) for r in listed] == [False, False, False]
    assert probed == [f"text of {again}", f"text of {first}"]
    assert unbounded.life_began == {("ns", KEY): alive}


# ------------------------------------------------------------------ the label of a key

_MEMORY_ID = "00000000-0000-0000-0000-00000000000a"
_ASKED = datetime(2024, 3, 1, tzinfo=UTC)


def _version_of_a_high_key() -> past_time.KeyAnswer:
    """A version labelled lower, of a key a later version labels `high`: what a
    sensitivity sweep leaves, the same text in both."""
    v1, v2 = INSTANTS.record_ns - 1, INSTANTS.record_ns + 10
    rows = [_row(v1, value="4111 1111 1111 1111", sensitivity="", content_sha256="ab" * 32)]
    return _judge(_bounds(v2, high=True, next_above=v2), _head(v2), rows=rows)


def test_a_version_of_a_high_key_answers_high() -> None:
    """A key labelled `high` in any version is `high` in every one: the answer of
    memory.get and of a memory.bulk_get entry says so, served and as the marker of a
    refused text. A key no version labels `high` keeps the version's own label."""
    from dataclasses import replace

    from server.memory.app.get_output import past_output

    answer = _version_of_a_high_key()
    assert answer.verdict == "value" and answer.row is not None
    assert answer.row.sensitivity == "" and answer.sensitivity == "high"
    assert past_output(answer, None).sensitivity == "high"
    marker = past_output(replace(answer, refused=True), None)
    assert (marker.value, marker.withheld, marker.sensitivity) == (None, "refused", "high")
    version = INSTANTS.record_ns - 1
    plain = _judge(_bounds(version), _head(version), rows=[_row(version, sensitivity="medium")])
    assert plain.sensitivity == "medium" == past_output(plain, None).sensitivity
    assert _judge(None, None).sensitivity == ""


def test_the_marker_of_a_hypothesis_version_serves_no_kind_state() -> None:
    """A refused or redacted version's marker holds no tags, so memory.list and memory.get
    at another time serve it no kind state; the version served whole serves the state its
    tags hold."""
    from dataclasses import replace

    from server.memory.app.get_output import past_output
    from server.memory.app.past_time_list import _entry

    version = INSTANTS.record_ns - 1
    row = _row(version, memory_type="hypothesis", tags=["kind-status:refuted"])
    answer = _judge(_bounds(version), _head(version), rows=[row])
    assert answer.serves_value
    listed = _entry(answer, row, 100).kind_state
    assert listed is not None and (listed.kind, listed.status) == ("hypothesis", "refuted")
    marker = replace(answer, refused=True)
    entry = _entry(marker, row, 100)
    assert entry.kind_state is None and "kind_state" not in entry.model_dump(mode="json")
    assert past_output(marker, None).kind_state is None


@pytest.mark.parametrize("op", ["memory.get", "memory.bulk_get", "memory.get_by_id"])
async def test_a_read_of_a_version_of_a_high_key_is_labelled_and_its_receipt_holds_no_hash(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The three reads label the version `high`. The receipt of a `high` head leaves out
    the content hash, which names a short secret as well as its text does; the version
    labelled lower holds the same text, so its receipt leaves the hash out too."""
    from server.memory.api.models_bulk import MemoryBulkGetInput
    from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput
    from server.memory.app import handlers, id_namespace, query, read_receipts
    from server.memory.domain.read_receipts import MEMORY, Noted, Notes

    answer = _version_of_a_high_key()
    assert answer.row is not None
    version = answer.row.version
    coverage = past_time._coverage(
        INSTANTS, "ns", [answer], history=past_time.HistoryStart(), window=None
    )
    audited: list[Any] = []

    def _ok(value: Any) -> Any:
        async def _answer(*_a: Any, **_k: Any) -> Any:
            return value

        return _answer

    async def _audit(_org: str, _ns: str, _agent: str, served: Any, **_: Any) -> None:
        audited.extend(served)

    monkeypatch.setattr(past_time, "read_keys", _ok(past_time.PastRead({"k": answer}, coverage)))
    monkeypatch.setattr(past_time, "audit_high_reads", _audit)
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_a, **_k: None)
    monkeypatch.setattr(id_namespace, "namespace_for_id", _ok("ns"))
    monkeypatch.setattr(past_time.store, "key_of_id", _ok(KEY))
    identity = {"org": "o", "namespace": "ns", "agent": "a"}
    notes: Notes = {}
    token = read_receipts._notes.set(read_receipts._Bag(notes))
    try:
        if op == "memory.get":
            asked = MemoryGetInput(**identity, memory_key="k", known_as_of=_ASKED)
            out: Any = await handlers._memory_get_at(asked, INSTANTS)
        elif op == "memory.bulk_get":
            many = MemoryBulkGetInput(**identity, memory_keys=["k"], known_as_of=_ASKED)
            out = (await query._bulk_get_at(many, INSTANTS, None)).results["k"]
        else:
            by_id = MemoryGetByIdInput(org="o", memory_id=_MEMORY_ID, known_as_of=_ASKED)
            out = await handlers._memory_get_by_id_at(by_id, INSTANTS)
    finally:
        read_receipts._notes.reset(token)
    assert (out.verdict, out.value, out.sensitivity) == ("value", "4111 1111 1111 1111", "high")
    assert [(key, row.version) for key, row in audited] == [("k", version)]
    assert notes == {(MEMORY, "ns", "k"): {version: Noted(version, "", withheld=True)}}


@pytest.mark.parametrize("scope_kind", ["namespace", "own_user"])
async def test_a_read_by_id_resolves_its_key_behind_the_delivery_barrier(
    monkeypatch: pytest.MonkeyPatch, scope_kind: str
) -> None:
    """Under the Postgres authority a write answers at its commit, before ClickHouse's
    history holds its version. A read by id sent a moment later waits at the barrier a
    read by key waits at, then resolves the id's key with sequential consistency. A
    token narrowed to one user waits there too, once its scoped head read has found the
    id. Fails when the key is read before the barrier: the history holds no version of
    the id yet, and the read answers it as an id never written."""
    import server.memory.store as memory_repo
    from server.core.ch import sequential_reads_active
    from server.identity.domain.read_scope import (
        WHOLE_NAMESPACE,
        ReadFilters,
        read_filters_bound,
    )
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app import handlers, id_namespace, read_receipts
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    version = INSTANTS.record_ns - 1
    answer = _judge(_bounds(version), _head(version), rows=[_row(version)])
    coverage = past_time._coverage(
        INSTANTS, "ns", [answer], history=past_time.HistoryStart(), window=None
    )
    scope = (
        WHOLE_NAMESPACE
        if scope_kind == "namespace"
        else ReadFilters(scope="own_user", user_id="u-1", session_id=None)
    )
    delivered: list[tuple[str, list[str], int]] = []
    heads: list[Any] = []

    async def _admit(org: str, namespaces: list[str], *, owed: int, **_kw: object) -> bool:
        delivered.append((org, namespaces, owed))
        return True

    async def _head_in_scope(*_a: Any, **kw: Any) -> MemoryRow:
        heads.append(kw["scope"])
        return _row(version)

    async def _key_of_id(*_a: Any, **_k: Any) -> Any:
        # ClickHouse holds the version once the barrier's wait has ended.
        return KEY if delivered and sequential_reads_active() else None

    async def _namespace(*_a: Any, **_k: Any) -> str:
        return "ns"

    async def _read(*_a: Any, **_k: Any) -> past_time.PastRead:
        return past_time.PastRead({"k": answer}, coverage)

    monkeypatch.setattr(past_time.pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit", _admit)
    monkeypatch.setattr(memory_repo, "get_by_id", _head_in_scope)
    monkeypatch.setattr(past_time.store, "key_of_id", _key_of_id)
    monkeypatch.setattr(id_namespace, "namespace_for_id", _namespace)
    monkeypatch.setattr(past_time, "read_keys", _read)
    asked = MemoryGetByIdInput(org="o", memory_id=_MEMORY_ID, as_of=_ASKED)
    token = read_receipts._notes.set(read_receipts._Bag())
    try:
        with read_filters_bound(None, scope):
            out = await handlers._memory_get_by_id_at(asked, INSTANTS)
    finally:
        read_receipts._notes.reset(token)
    assert (out.found, out.verdict, out.memory_key) == (True, "value", "k")
    assert delivered == [("o", ["ns"], pg_memory.MEMORY_ROW)]
    # Only the narrowed token reads the head under its scope before the barrier.
    assert heads == ([scope] if scope.narrowed else [])


@pytest.mark.parametrize("live", [True, False])
async def test_a_read_by_id_outside_the_callers_scope_waits_at_no_barrier(
    monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    """A token narrowed to one user's rows asks for another user's id, in a namespace it
    holds a role on that has a revision ClickHouse does not hold yet. The id answers at
    once as one never written: the scope decides before the barrier, by the head of an
    id that has a live one and by the history of an id that has none. Fails when the
    barrier is waited at first: the read answers 503 PROJECTION_BEHIND, which an id
    never written does not."""
    import server.memory.store as memory_repo
    from server.identity.domain.read_scope import ReadFilters, read_filters_bound
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app import handlers, id_namespace
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation

    own_user = ReadFilters(scope="own_user", user_id="u-1", session_id=None)
    scopes: list[tuple[str, Any]] = []

    async def _behind(*_a: Any, **_k: Any) -> bool:
        raise ProjectionBehindError("the namespace has an undelivered revision")

    async def _no_head(*_a: Any, **kw: Any) -> Any:
        scopes.append(("head", kw["scope"]))
        return None

    async def _no_key(*_a: Any, **kw: Any) -> Any:
        scopes.append(("history", kw["scope"]))
        return None

    async def _namespace(*_a: Any, **_k: Any) -> str | None:
        return "ns" if live else None

    async def _history_namespace(*_a: Any, **_k: Any) -> str:
        return "ns"

    monkeypatch.setattr(past_time.pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit", _behind)
    monkeypatch.setattr(memory_repo, "get_by_id", _no_head)
    monkeypatch.setattr(past_time.store, "key_of_id", _no_key)
    monkeypatch.setattr(id_namespace, "namespace_for_id", _namespace)
    monkeypatch.setattr(handlers, "_history_namespace_of_id", _history_namespace)
    asked = MemoryGetByIdInput(org="o", memory_id=_MEMORY_ID, as_of=_ASKED)
    with read_filters_bound(None, own_user):
        out = await handlers._memory_get_by_id_at(asked, INSTANTS)
    never_written = past_time.unresolved(INSTANTS).coverage
    assert (out.found, out.verdict, out.coverage) == (False, "no_recorded_assertion", never_written)
    assert scopes == [("head" if live else "history", own_user)]


@pytest.mark.parametrize("live", [True, False])
@pytest.mark.parametrize("inside", [True, False])
@pytest.mark.parametrize("narrowed", [True, False])
async def test_a_read_by_id_on_clickhouse_alone_reads_its_key_once(
    monkeypatch: pytest.MonkeyPatch, live: bool, inside: bool, narrowed: bool
) -> None:
    """On ClickHouse alone there is no delivery barrier, so a token narrowed to one user
    resolves the id's key with the one scoped history read a whole-namespace token sends:
    an id outside the scope answers as one never written, and one inside it resolves.
    Fails when the scope pre-check runs here too: a live id sends the head reads of
    loom.memory first, and an id with no live head reads the history first without
    sequential consistency, and again when it is in scope."""
    from server.core.ch import sequential_reads_active
    from server.identity.domain.read_scope import (
        WHOLE_NAMESPACE,
        ReadFilters,
        read_filters_bound,
    )
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app import handlers, id_namespace, read_receipts
    from server.memory.store import pg_memory
    from tests.unit.ch_fake import RecordingCH

    version = INSTANTS.record_ns - 1
    answer = _judge(_bounds(version), _head(version), rows=[_row(version)])
    coverage = past_time._coverage(
        INSTANTS, "ns", [answer], history=past_time.HistoryStart(), window=None
    )
    scope = (
        ReadFilters(scope="own_user", user_id="u-1", session_id=None)
        if narrowed
        else WHOLE_NAMESPACE
    )
    sequential: list[bool] = []

    def _history(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        sequential.append(sequential_reads_active())
        key = {"agent": "a", "user_id": "u-1", "session_id": "-", "memory_key": "k"}
        return [key] if inside else []

    async def _no_barrier(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("ClickHouse alone has no delivery barrier")

    async def _namespace(*_a: Any, **_k: Any) -> str | None:
        return "ns" if live else None

    async def _history_namespace(*_a: Any, **_k: Any) -> str:
        return "ns"

    async def _read(*_a: Any, **_k: Any) -> past_time.PastRead:
        return past_time.PastRead({"k": answer}, coverage)

    monkeypatch.setattr(past_time.pg, "enabled", lambda: False)
    ch = RecordingCH().on("FROM loom.memory_versions", _history).install(monkeypatch)
    monkeypatch.setattr(pg_memory, "barrier", _no_barrier)
    monkeypatch.setattr(id_namespace, "namespace_for_id", _namespace)
    monkeypatch.setattr(handlers, "_history_namespace_of_id", _history_namespace)
    monkeypatch.setattr(past_time, "read_keys", _read)
    asked = MemoryGetByIdInput(org="o", memory_id=_MEMORY_ID, as_of=_ASKED)
    token = read_receipts._notes.set(read_receipts._Bag())
    try:
        with read_filters_bound(None, scope):
            out = await handlers._memory_get_by_id_at(asked, INSTANTS)
    finally:
        read_receipts._notes.reset(token)
    [read] = ch.calls
    assert "FROM loom.memory_versions" in read.sql
    assert ("u-1" in read.params.values()) == narrowed
    assert sequential == [True]
    if inside:
        assert (out.found, out.memory_key) == (True, "k")
    else:
        never_written = past_time.unresolved(INSTANTS).coverage
        assert (out.found, out.verdict, out.coverage) == (
            False,
            "no_recorded_assertion",
            never_written,
        )


# ------------------------------------------------------------------ a field whitelist


@pytest.mark.parametrize("op", ["memory.get", "memory.bulk_get"])
async def test_a_field_whitelist_keeps_why_a_past_answer_reads_as_it_does(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """`fields` cuts an answer for another time to the names asked, and still says why
    a `value` answer has no text (`withheld`) and that a served text's key was deleted
    since (`since`): without them a refused version reads as one that held null, and a
    deleted key's text as live."""
    from dataclasses import replace

    from server.memory.api.models_bulk import MemoryBulkGetInput
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app import handlers, query

    version = INSTANTS.record_ns - 1
    # versions written in Loom: the class a field whitelist keeps is the one each stores
    written = {"source_class": "asserted"}
    held = _judge(
        _bounds(version), _head(version), rows=[_row(version, value="the vault code", **written)]
    )
    deleted = _judge(
        _bounds(version + 5, last_delete=version + 5),
        _head(version + 5, tombstoned_at=NOW),
        rows=[_row(version, value="kept in history", **written)],
    )
    answers = {"copy": replace(held, refused=True), "original": deleted}
    assert (deleted.verdict, deleted.since, deleted.serves_value) == ("value", "deleted", True)
    coverage = past_time._coverage(
        INSTANTS, "ns", list(answers.values()), history=past_time.HistoryStart(), window=None
    )

    async def _read(*_a: Any, **_k: Any) -> past_time.PastRead:
        return past_time.PastRead(answers, coverage)

    monkeypatch.setattr(past_time, "read_keys", _read)
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_a, **_k: None)
    asked = {"org": "o", "namespace": "ns", "agent": "a", "known_as_of": _ASKED}
    dumps: dict[str, dict[str, Any]] = {}
    if op == "memory.get":
        for key in answers:
            one = MemoryGetInput(**asked, memory_key=key, fields=["value"])
            dumps[key] = (await handlers.handle_memory_get(one)).model_dump(mode="json")
            assert dumps[key].pop("coverage")["namespace"] == "ns"
    else:
        many = MemoryBulkGetInput(**asked, memory_keys=list(answers), fields=["value"])
        out = (await query.handle_memory_bulk_get(many)).model_dump(mode="json")
        assert out["coverage"]["namespace"] == "ns"
        dumps = out["results"]
    shape = {"found": True, "unchanged": False, "source_class": "asserted", "verdict": "value"}
    assert dumps["copy"] == {**shape, "value": None, "withheld": "refused", "since": "current"}
    assert dumps["original"] == {
        **shape,
        "value": "kept in history",
        "withheld": None,
        "since": "deleted",
    }


# ------------------------------------------------------------------ failing stores


class _Down(RuntimeError):
    pass


def _stub(monkeypatch: pytest.MonkeyPatch, failing: str, *, served: bool = False) -> None:
    """Every statement of the read answers, except `failing`, which raises. With
    `served` the history holds one version of the key, so the read serves a value."""
    from server.memory.app.search import pg_validation

    async def _fail(*_a: Any, **_k: Any) -> Any:
        raise _Down(failing)

    def _ok(value: Any) -> Any:
        async def _answer(*_a: Any, **_k: Any) -> Any:
            return value

        return _answer

    version = INSTANTS.record_ns - 1
    held: dict[str, Any] = {"versions_at": {}, "bounds_and_heads": ({}, {}, None)}
    if served:
        held = {
            "versions_at": {KEY: [_row(version)]},
            "bounds_and_heads": (
                _named({KEY: _bounds(version)}),
                _named({KEY: _head(version)}),
                None,
            ),
        }
    stubs: dict[str, tuple[Any, str, Any]] = {
        "admit": (pg_validation, "admit", False),
        "versions_at": (past_time.store, "versions_at", held["versions_at"]),
        # A page reads the text of the versions it serves apart from the walk.
        "version_rows": (
            past_time.store,
            "version_rows",
            {(key, rows[0].version): rows[0] for key, rows in held["versions_at"].items()},
        ),
        "bounds_and_heads": (past_time.store, "bounds_and_heads", held["bounds_and_heads"]),
        "holders_at": (past_time.store, "holders_at", {}),
        "history_start": (past_time.store, "before_retained_history", False),
        "earliest": (past_time.store, "oldest_version", 0),
        "whole_probe": (past_time.refusal_store, "refused_values", False),
    }
    for name, (owner, attr, value) in stubs.items():
        monkeypatch.setattr(owner, attr, _fail if name == failing else _ok(value))

    async def _no_match(_ch: Any, reads: Any) -> list[bool]:
        return [False for _ in reads]  # one answer for each probe whose sizes were read

    monkeypatch.setattr(
        past_time.refusal_store, "refused_sized", _fail if failing == "refusals" else _no_match
    )

    async def _ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        # One statement reads the erasure ledger and the sizes of each refusal probe:
        # no erasure, and no size in any probe's scope.
        return [], [[] for _ in probes]

    monkeypatch.setattr(
        past_time.store, "ledger_and_sizes", _fail if failing == "ledger" else _ledger
    )


@pytest.mark.parametrize(
    ("failing", "served"),
    [
        ("admit", False),
        ("versions_at", False),
        ("bounds_and_heads", False),
        ("holders_at", False),  # the wider lookup runs when the exact identity holds none
        ("history_start", False),
        ("ledger", False),
        ("ledger", True),
        ("refusals", True),  # the probe runs on a served value
    ],
)
async def test_a_failing_statement_fails_the_request(
    monkeypatch: pytest.MonkeyPatch, failing: str, served: bool
) -> None:
    """Each statement of the read, the barrier, the erasure ledger and the refusal probe
    included, fails the request when it fails: no answer is built from the ones that
    succeeded."""
    _stub(monkeypatch, failing, served=served)
    with pytest.raises(_Down, match=failing):
        await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)


async def test_the_oldest_version_of_the_namespace_is_read_only_when_the_setting_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The aggregate over the namespace's version range grows with the namespace, so a
    read runs it only with `past_time_retained_from` on. Off, the read asks whether the
    history reaches the time asked and reports no `retained_from`."""
    _stub(monkeypatch, "earliest")
    assert past_time.settings.past_time_retained_from is False
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert read.coverage.kinds[0].retained_from is None and read.coverage.complete is True

    async def _before(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(past_time.store, "before_retained_history", _before)
    early = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert [g.reason for g in early.coverage.gaps] == ["before_retained_history"]
    assert early.coverage.kinds[0].retained_from is None

    monkeypatch.setattr(past_time.settings, "past_time_retained_from", True)
    with pytest.raises(_Down, match="earliest"):
        await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)

    async def _oldest(*_a: Any, **_k: Any) -> int:
        return INSTANTS.record_ns + 5

    monkeypatch.setattr(past_time.store, "oldest_version", _oldest)
    dated = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert [g.reason for g in dated.coverage.gaps] == ["before_retained_history"]
    assert dated.coverage.kinds[0].retained_from is not None


async def test_a_read_that_found_a_version_does_not_ask_where_the_history_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version at or below the record time, inside the caller's scope, was read: the
    time asked is not before retained history, and the statement that asks is not sent."""
    _stub(monkeypatch, "history_start", served=True)
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert read.answers["k"].serves_value is True
    assert "before_retained_history" not in [g.reason for g in read.coverage.gaps]


async def test_a_widened_read_reads_bounds_and_heads_once_for_the_identity_it_settled_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exact identity holds no version, so the read widens to the identity that
    does. The bounds and the heads are read once, for that identity: the ones of the
    exact identity would decide nothing."""
    _stub(monkeypatch, "none")
    version = INSTANTS.record_ns - 1
    wider = ("b", "-", "s-2", "k")
    sent: list[tuple[str, list[Any]]] = []

    async def _versions(_o: str, _n: str, ids: list[Any], *_a: Any, **_k: Any) -> Any:
        sent.append(("versions_at", list(ids)))
        return {wider: [_row(version)]} if wider in ids else {}

    async def _holders(_o: str, _n: str, keys: list[str], *_a: Any, **_k: Any) -> Any:
        sent.append(("holders_at", list(keys)))
        return {"k": wider}

    async def _bounds_heads(_o: str, _n: str, ids: list[Any], *_a: Any, **_k: Any) -> Any:
        sent.append(("bounds_and_heads", list(ids)))
        return _named({wider: _bounds(version)}), _named({wider: _head(version)}), None

    monkeypatch.setattr(past_time.store, "versions_at", _versions)
    monkeypatch.setattr(past_time.store, "holders_at", _holders)
    monkeypatch.setattr(past_time.store, "bounds_and_heads", _bounds_heads)
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert read.answers["k"].serves_value is True
    assert sent == [
        ("versions_at", [KEY]),
        ("holders_at", ["k"]),
        ("versions_at", [wider]),
        ("bounds_and_heads", [wider]),
    ]


@pytest.mark.parametrize(
    ("identity", "kept"),
    [
        (("*", "alice", "s1"), ("alice", "s1")),
        # '-' and '*' open the axis, as before.
        (("*", "-", "-"), (None, None)),
        (("*", "*", "*"), (None, None)),
    ],
)
async def test_a_read_under_any_agent_keeps_a_named_user_and_session(
    monkeypatch: pytest.MonkeyPatch,
    identity: tuple[str, str, str],
    kept: tuple[str | None, str | None],
) -> None:
    """The `*` agent reads the newest holder of the key, of the user and the session
    the read names, as memory.get does with no time field."""
    _stub(monkeypatch, "none")
    asked: list[tuple[str | None, str | None]] = []

    async def _holders(*_a: Any, user_id: str | None, session_id: str | None, **_k: Any) -> Any:
        asked.append((user_id, session_id))
        return {}

    monkeypatch.setattr(past_time.store, "holders_at", _holders)
    await past_time.read_keys("o", "ns", identity, ["k"], INSTANTS)
    assert asked == [kept]


async def test_the_holders_statement_binds_the_user_and_the_session_it_is_given() -> None:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    sent: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            sent.append((sql, params))
            return []

    for user, session in (("alice", "s1"), (None, None)):
        await past_time.store.holders_at(
            "o", "ns", ["k"], 1, user_id=user, session_id=session, scope=WHOLE_NAMESPACE, ch=_CH()
        )
    (named, named_params), (opened, _) = sent
    assert "user_id = {uid:String}" in named and "session_id = {sid:String}" in named
    assert (named_params["uid"], named_params["sid"]) == ("alice", "s1")
    assert "user_id =" not in opened and "session_id =" not in opened


async def test_bounds_and_heads_are_one_statement() -> None:
    """One statement answers the three: a row of the history's leg is a key's bounds, a
    row of the head's leg its head, and the row of the directory's leg the namespace's
    registration. A key with a head and no history has a head only."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store

    created = NOW - timedelta(days=1)
    lagging = ("a", "-", "-", "lagging")
    key_cols = {"namespace": "ns"} | dict(
        zip(("agent", "user_id", "session_id", "memory_key"), KEY, strict=True)
    )
    blank = {"last_delete": 0, "next_above": 0, "next_found_above": 0,
             "next_served_above": 0, "high": 0, "anonymized_through": 0,
             "anonymized_at": None, "turns": []}  # fmt: skip
    rows = [
        {**key_cols, "head": 0, "newest": 7, **blank, "next_above": 9, "first_write": created,
         "newest_state": ("abc", "active"), "head_tombstoned_at": None,
         "head_expires_at": None},
        {**key_cols, "head": 1, "newest": 9, **blank, "first_write": created,
         "newest_state": ("", "active"), "head_tombstoned_at": NOW, "head_expires_at": None},
        {**key_cols, "memory_key": "lagging", "head": 1, "newest": 4, **blank,
         "first_write": created, "newest_state": ("", "superseded"),
         "head_tombstoned_at": None, "head_expires_at": NOW},
        {**dict.fromkeys(key_cols, ""), "head": 2, "newest": 45, **blank,
         "first_write": created, "newest_state": ("", ""), "head_tombstoned_at": None,
         "head_expires_at": None},
    ]  # fmt: skip
    sent: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append(sql)
            assert params["k"] == 8 and params["ids"] == [KEY, lagging]
            return rows

    bounds, heads, registration = await store.bounds_and_heads(
        "o", "ns", [KEY, lagging], 8, scope=WHOLE_NAMESPACE, ch=_CH()  # type: ignore[arg-type]
    )  # fmt: skip
    assert len(sent) == 1
    assert "FROM loom.memory_versions" in sent[0] and "FROM loom.memory FINAL" in sent[0]
    # The directory leg reads the namespace's row by its whole sort key.
    directory = sent[0].split("FROM loom.namespaces FINAL")[1]
    assert "WHERE org = {org:String} AND namespace = {ns:String}" in directory
    assert registration == Registration(retention_days=45, created_at=created)
    # A select alias shadows the column of its name: one named `tombstoned_at` would
    # make the history leg's `maxIf(version, tombstoned_at IS NOT NULL)` count nothing.
    assert "AS tombstoned_at" not in sent[0] and "AS expires_at" not in sent[0]
    assert bounds == {KEY: {"ns": _bounds(7, next_above=9, first_write=created)}}
    assert heads == {
        KEY: {"ns": Head(9, NOW, None, created, "active")},
        lagging: {"ns": Head(4, None, NOW, created, "superseded")},
    }


async def test_a_served_value_passes_the_probe_and_a_refused_one_is_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(monkeypatch, "none", served=True)
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert read.answers["k"].serves_value is True

    async def _refused(_ch: Any, reads: Any) -> list[bool]:
        return [True for _ in reads]

    monkeypatch.setattr(past_time.refusal_store, "refused_sized", _refused)
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    answer = read.answers["k"]
    assert answer.refused is True and answer.serves_value is False and answer.found is True


@pytest.mark.parametrize(
    "scope_holds",
    [[], [("literal", 3)], [("anchor", 9)], [("value", 0)], [("literal", 11)]],
)
async def test_a_served_read_sends_three_statements_and_the_match_for_a_scope_that_holds_one(
    monkeypatch: pytest.MonkeyPatch, scope_holds: list[tuple[str, int]]
) -> None:
    """A read that serves a key under the identity asked sends three statements: the
    versions; the bounds, the heads and the namespace's directory row; and the erasure
    ledger with the sizes of the refusal probe. The probe's digest match is a fourth,
    sent when the scope holds a literal or an anchor no longer than the text, or the
    hash of a whole value: a match skipped for any of the three would serve a deleted
    text. A literal longer than the text cannot lie in it, and sends none."""
    from server.memory.app.search import pg_validation
    from server.memory.store import past_time as store
    from tests.unit.ch_fake import RecordingCH

    version = INSTANTS.record_ns - 1
    created = NOW - timedelta(days=1)
    key_cols = {"namespace": "ns"} | dict(
        zip(("agent", "user_id", "session_id", "memory_key"), KEY, strict=True)
    )
    blank = {"last_delete": 0, "next_above": 0, "next_found_above": 0, "next_served_above": 0,
             "high": 0, "anonymized_through": 0, "anonymized_at": None, "first_write": created,
             "head_tombstoned_at": None, "head_expires_at": None, "turns": []}  # fmt: skip
    legs = [
        {**key_cols, "head": 0, "newest": version, **blank, "newest_state": ("abc", "active")},
        {**key_cols, "head": 1, "newest": version, **blank, "newest_state": ("", "active")},
        {**dict.fromkeys(key_cols, ""), "head": 2, "newest": 0, **blank,
         "newest_state": ("", "")},
    ]  # fmt: skip
    # The key lies under no user: the rows of its scope name the user `-`.
    held = [
        {"units": units, "scope_type": "identity", "scope_value": "-", "kind": kind}
        for kind, units in scope_holds
    ]
    text = "one two three four five six seven eight nine ten"

    def _answer(sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM loom.memory_versions FINAL" in sql:
            return [key_cols]
        if "FROM loom.erasure_requests" in sql:
            return held  # no erasure, and what the probe's scope holds
        # No digest matches.
        return legs if "FROM loom.memory FINAL" in sql else []

    async def _admitted(*_a: Any, **_k: Any) -> bool:
        return False

    ch = RecordingCH().on("", _answer).install(monkeypatch, "server.memory.app.past_time")
    monkeypatch.setattr(store, "_hydrate", lambda _r: _row(version, value=text))
    monkeypatch.setattr(pg_validation, "admit", _admitted)
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert read.answers["k"].serves_value is True
    sent = [" ".join(s.sql.split()) for s in ch.calls]
    versions, bounds, ledger, *match = sent
    assert "FROM loom.memory_versions FINAL" in versions
    for table in ("loom.memory_versions", "loom.memory FINAL", "loom.namespaces FINAL"):
        assert f"FROM {table}" in bounds
    # The ledger leg is the erasure fence's own predicate, and one leg reads the refusal
    # scopes of the read's users, bounded by the longest text served.
    assert "FROM loom.erasure_requests FINAL WHERE org = {org:String} AND (status !=" in ledger
    assert "scope_type NOT IN ('namespace', 'user_id', 'session')" in ledger
    assert "FROM loom.memory_refusals WHERE org={org:String} AND ((scope_kind IN" in ledger
    assert "user_id IN {uids:Array(String)}" in ledger and "units <= {max:UInt32}" in ledger
    assert "{uid:String}" not in ledger.split("FROM loom.memory_refusals", 1)[1]
    assert ledger.count("UNION ALL") == 1
    # The hash of a whole value has no size: the leg reads it whatever the text's length.
    assert "(kind = 'value' OR (kind IN ('literal', 'anchor') AND" in ledger
    ledger_params = ch.calls[2].params
    assert (ledger_params["uids"], ledger_params["max"]) == (["-"], 10)
    if scope_holds in ([], [("literal", 11)]):
        assert match == []
        return
    assert match and all("FROM loom.memory_refusals" in m for m in match)
    assert "{candidates:" in match[0]


async def test_an_erasure_read_with_the_sizes_drops_the_key_before_any_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answers are judged first under no fence, to name the texts the statement
    that reads the ledger reads the sizes for. An erasure that statement finds still
    decides: the key answers as one that never existed, and nothing is matched."""
    _stub(monkeypatch, "refusals", served=True)  # a digest match would fail the request

    async def _ledger(*_a: Any, **_k: Any) -> Any:
        return [("namespace", "ns")], [[]]

    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _ledger)
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    answer = read.answers["k"]
    assert answer.dropped is True and answer.found is False and answer.serves_value is False


async def test_a_group_that_lost_a_key_to_the_fence_is_probed_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sizes read with the ledger are those of the texts judged under no fence. A
    group the fence then took a key from is probed again, for the texts it still
    serves, so no size read for a dropped text decides a served one."""
    _stub(monkeypatch, "refusals", served=True)  # the sized match must not run
    version = INSTANTS.record_ns - 1
    other = ("a", "-", "-", "merged")
    probed: list[list[Any]] = []

    async def _versions(*_a: Any, **_k: Any) -> Any:
        merged = _row(version, memory_key="merged", value="w", tags=["consolidated"])
        return {KEY: [_row(version)], other: [merged]}

    async def _bounds_heads(*_a: Any, **_k: Any) -> Any:
        keys = (KEY, other)
        return (
            _named(dict.fromkeys(keys, _bounds(version))),
            _named(dict.fromkeys(keys, _head(version))),
            None,
        )

    async def _ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        assert [len(p.inspected) for p in probes] == [2]  # both texts, under no fence
        return [("user_id", "bob")], [[]]

    async def _whole(_ch: Any, _key: Any, values: list[Any], *, erasure_only: bool) -> bool:
        probed.append(list(values))
        return False

    monkeypatch.setattr(past_time.store, "versions_at", _versions)
    monkeypatch.setattr(past_time.store, "bounds_and_heads", _bounds_heads)
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _ledger)
    monkeypatch.setattr(past_time.refusal_store, "refused_values", _whole)
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k", "merged"], INSTANTS)
    assert read.answers["merged"].dropped is True
    assert read.answers["k"].serves_value is True
    assert probed == [["v"]]


# Six served keys under three users: (key, user, whether a delete followed the version
# served, which probes it with the erasure-only scope).
_SERVED = [
    ("a", "u1", False),
    ("b", "u1", True),
    ("c", "u2", False),
    ("d", "u2", False),
    ("e", "u2", True),
    ("f", "u3", False),
]


def _served_by_three_users() -> dict[str, past_time.KeyAnswer]:
    version = INSTANTS.record_ns - 1
    deleted = _bounds(version + 4, last_delete=version + 2)
    answers = {}
    for key, user, gone in _SERVED:
        bounds, head = (deleted, _head(version + 4)) if gone else (_bounds(version), _head(version))
        row = _row(version, memory_key=key, user_id=user, value=f"text of {key}")
        answers[key] = _judge(bounds, head, rows=[row])
        assert answers[key].since == ("deleted" if gone else "current")
    return answers


async def test_under_the_postgres_authority_the_probe_of_many_users_is_one_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority every served key is probed in one call, each with
    its own text in its own user's scope and erasure-only as its group is, so a page
    takes one pooled connection however many users its keys lie under, and no group
    or key is probed apart."""
    from server.memory.domain.refusals import inspect

    answers = _served_by_three_users()
    calls: list[list[Any]] = []

    async def _no_group_probe(*_a: Any, **_k: Any) -> bool:
        raise AssertionError("no per-group probe under the Postgres authority")

    def _no_clickhouse() -> Any:
        raise AssertionError("no ClickHouse client under the Postgres authority")

    async def _many(probes: list[Any]) -> list[bool]:
        calls.append(list(probes))
        return [probe.inspected == (inspect("text of d"),) for probe in probes]

    monkeypatch.setattr(past_time.pg, "enabled", lambda: True)
    monkeypatch.setattr(past_time.refusal_store, "refused_values", _no_group_probe)
    monkeypatch.setattr(past_time, "get_client", _no_clickhouse)
    monkeypatch.setattr(past_time.refusal_store, "refused_values_many", _many)
    assert await past_time._refused("o", "ns", answers, {}) == {"d"}
    # One call, one probe for each served key, with that key's own text.
    assert len(calls) == 1
    assert [(probe.key, probe.erasure_only, probe.inspected) for probe in calls[0]] == [
        (("o", "ns", user), gone, (inspect(f"text of {key}"),)) for key, user, gone in _SERVED
    ]


async def test_on_clickhouse_alone_the_probe_never_reaches_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ClickHouse alone (and on chDB) the groups whose sizes were read are matched
    in one statement, a group the fence took a key from is probed whole, and each key of
    a group that matched is probed alone, as before the Postgres batch: no probe goes to
    Postgres."""
    from server.memory.store.refusals import read_probe

    answers = _served_by_three_users()

    async def _no_batch(*_a: Any, **_k: Any) -> list[bool]:
        raise AssertionError("no Postgres batch with ClickHouse alone")

    sized_calls: list[list[Any]] = []

    async def _sized(_ch: Any, reads: list[Any]) -> list[bool]:
        sized_calls.append([probe.key[2] for probe, _ in reads])
        return [probe.key[2] == "u2" and not probe.erasure_only for probe, _ in reads]

    whole: list[tuple[str, bool, list[Any]]] = []

    async def _values(_ch: Any, key: Any, values: list[Any], *, erasure_only: bool) -> bool:
        whole.append((key[2], erasure_only, list(values)))
        return values == ["text of d"] or values == ["text of f"]

    def _probe(user: str, keys: list[str], erasure_only: bool) -> Any:
        values = [f"text of {key}" for key in keys]
        probe = read_probe(("o", "ns", user), values, erasure_only=erasure_only)
        return past_time._Sized(tuple(keys), probe, (1,))

    monkeypatch.setattr(past_time.refusal_store, "refused_values_many", _no_batch)
    monkeypatch.setattr(past_time.refusal_store, "refused_sized", _sized)
    monkeypatch.setattr(past_time.refusal_store, "refused_values", _values)
    sized = {
        ("u1", False): _probe("u1", ["a"], False),
        ("u1", True): _probe("u1", ["b"], True),
        ("u2", False): _probe("u2", ["c", "d"], False),
        ("u2", True): _probe("u2", ["e"], True),
        # The fence took a key from u3's group: its sizes were read for another text.
        ("u3", False): _probe("u3", ["f", "gone"], False),
    }
    assert await past_time._refused("o", "ns", answers, sized) == {"d", "f"}
    assert sized_calls == [["u1", "u1", "u2", "u2"]]
    assert whole == [
        ("u2", False, ["text of c"]),
        ("u2", False, ["text of d"]),
        ("u3", False, ["text of f"]),
    ]


async def test_the_folded_statement_splits_the_ledger_from_each_probes_sizes() -> None:
    """One statement answers the erasure ledger and the sizes of each refusal probe: a
    row with no kind is an erasure, and any other names what one refusal scope holds,
    which each probe whose scope it is takes as a size (0 for an anchor, -2 for the
    hash of a whole value). A size that reached no probe would leave the digest match
    no passage length to look for, and a text that contains a deleted passage would be
    served; a point deletion's size that reached an erasure-only probe would withhold
    the history that deletion kept."""
    from server.memory.store import past_time as store
    from server.memory.store.refusals import read_probe

    rows = [
        {"units": -1, "scope_type": "user_id", "scope_value": "bob", "kind": ""},
        {"units": 2, "scope_type": "identity", "scope_value": "alice", "kind": "literal"},
        # Longer than any text of alice's probe: it cannot lie in one.
        {"units": 3, "scope_type": "identity", "scope_value": "alice", "kind": "literal"},
        # A point deletion under no user: outside the erasure-only probe of that scope.
        {"units": 2, "scope_type": "identity", "scope_value": "-", "kind": "literal"},
        {"units": 0, "scope_type": "erased_identity", "scope_value": "-", "kind": "value"},
        # The namespace's own scope reaches every user.
        {"units": 2, "scope_type": "namespace", "scope_value": "", "kind": "anchor"},
        # A deletion of another user everywhere reaches neither probe.
        {"units": 1, "scope_type": "user_id", "scope_value": "carol", "kind": "literal"},
    ]
    sent: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append((sql, params))
            return rows

    probes = [
        read_probe(("o", "ns", "alice"), ["one text"], erasure_only=False),
        read_probe(("o", "ns", "-"), ["another text"], erasure_only=True),
    ]
    read = await store.ledger_and_sizes("o", "ns", 100, 5, probes, ch=_CH())  # type: ignore[arg-type]
    assert read == ([("user_id", "bob")], [[0, 2], [-2, 0]])
    assert len(sent) == 1
    sql, params = sent[0]
    # One leg reads the scopes of both probes' users, bounded by the longest text.
    assert sql.count("UNION ALL") == 1 and "user_id IN {uids:Array(String)}" in sql
    assert (params["uids"], params["max"]) == (["-", "alice"], 2)


async def test_user_ids_past_one_parameter_are_sized_and_matched_a_batch_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page under users whose ids do not fit one bound parameter reads the sizes and
    runs the digest match once for each batch of ids, and answers as one statement
    over all of them would. A match that bound every id in one parameter is refused
    by ClickHouse on every try; one that matched a batch against another batch's
    users would withhold a text its user never deleted."""
    from server.core import ch_params
    from server.memory.domain import refusals
    from server.memory.store import past_time as store
    from server.memory.store import refusals as refusal_store

    users = [f"user-{n:03d}-" + "x" * 400 for n in range(400)]
    assert not ch_params.fits(users)
    probes = [
        refusal_store.read_probe(("o", "ns", user), [f"text of {n}"], erasure_only=False)
        for n, user in enumerate(users)
    ]

    def digest(n: int) -> str:
        return str(next(iter(refusals.inspect(f"text of {n}")[0]))[2])

    # (scope kind, holder, hash): two users hold a deletion of their own text, one holds
    # a deletion of another user's text, and the namespace's scope holds one more.
    held = [
        ("identity", users[3], digest(3)),
        ("identity", users[397], digest(397)),
        ("identity", users[200], digest(5)),
        ("namespace", "", digest(250)),
    ]
    sent: list[dict[str, Any]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append(params)
            reached = [row for row in held if row[0] == "namespace" or row[1] in params["uids"]]
            if "FROM loom.erasure_requests" in sql:
                return [
                    {"units": 0, "scope_type": kind, "scope_value": holder, "kind": "value"}
                    for kind, holder, _ in reached
                ]
            return [
                {"held_kind": kind, "holder": holder, "held": "value", "size": 0, "hash": hash_}
                for kind, holder, hash_ in reached
                if ("value", 0, hash_) in params.get("candidates", ())
            ]

    async def answers() -> tuple[list[list[int]], list[bool]]:
        ch: Any = _CH()
        _, sizes = await store.ledger_and_sizes("o", "ns", 100, 5, probes, ch=ch)
        return sizes, await refusal_store.refused_sized(ch, list(zip(probes, sizes, strict=True)))

    sizes, matched = await answers()
    assert len({tuple(params["uids"]) for params in sent}) > 1, "the ids fit one batch"
    assert all(ch_params.fits(params["uids"]) for params in sent)
    assert [n for n, hit in enumerate(matched) if hit] == [3, 250, 397]
    assert [n for n, own in enumerate(sizes) if own == [refusal_store.WHOLE_VALUE]] == list(
        range(400)
    )
    # The same probes with every id in one parameter: the sizes and the matches agree.
    batches = len(sent)
    whole = 1 << 30
    for module in (store, refusal_store):
        monkeypatch.setattr(
            module, "chunks", lambda values, limit=whole: ch_params.chunks(values, limit=limit)
        )
    sent.clear()
    assert await answers() == (sizes, matched)
    assert len(sent) < batches and {len(params["uids"]) for params in sent} == {400}


@pytest.mark.parametrize(
    ("holders", "statements"),
    [
        ([], 1),  # the ledger with the sizes of every user's scope
        (["u17"], 2),  # and the digest match, sent once for the page
        ([""], 2),  # the namespace's own scope reaches every user: still one match
    ],
)
async def test_a_page_under_twenty_users_reads_their_refusal_scopes_in_one_statement(
    monkeypatch: pytest.MonkeyPatch, holders: list[str], statements: int
) -> None:
    """A page whose keys lie under twenty users reads the sizes of every user's refusal
    scope in the statement that reads the erasure ledger, and sends one digest match
    for the page when a scope holds a deletion. A statement for each user would be
    twenty and more for this page; a user left out of the sizes while their scope
    holds a deletion would be served their deleted text, and a deletion the
    namespace's scope holds withholds the one text it names, not every user's."""
    from server.memory.domain import refusals
    from server.memory.store import past_time as store
    from server.memory.store.past_time import ScopeQuery
    from tests.unit.ch_fake import RecordingCH

    _stub(monkeypatch, "none")
    version = INSTANTS.record_ns - 1
    users = 20
    ids = [("a", f"u{n:02d}", "-", f"k{n:02d}") for n in range(users)]
    rows = {
        key: _row(version, user_id=key[1], memory_key=key[3], value=f"text of {key[3]}")
        for key in ids
    }
    deleted = ids[17]

    def _ok(value: Any) -> Any:
        async def _answer(*_a: Any, **_k: Any) -> Any:
            return value

        return _answer

    # The hash of the whole text one user deleted, held by that user's scope or by the
    # namespace's own.
    _, _, digest = next(iter(refusals.inspect(f"text of {deleted[3]}")[0]))

    def _refusals(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        scopes = [("namespace" if holder == "" else "identity", holder) for holder in holders]
        if "FROM loom.erasure_requests" in sql:
            assert params["uids"] == [key[1] for key in ids]
            return [
                {"units": 0, "scope_type": kind, "scope_value": holder, "kind": "value"}
                for kind, holder in scopes
            ]
        # The digest match of the page: the scope holds the deleted text's hash.
        assert ("value", 0, digest) in params["candidates"]
        return [
            {"held_kind": kind, "holder": holder, "held": "value", "size": 0, "hash": digest}
            for kind, holder in scopes
        ]

    keys = [store.ReducedKey(key, version, False) for key in ids]
    monkeypatch.setattr(past_time.store, "keys_at", _ok(keys))
    monkeypatch.setattr(past_time.store, "versions_at", _ok({k: [r] for k, r in rows.items()}))
    monkeypatch.setattr(
        past_time.store, "version_rows", _ok({(k, version): r for k, r in rows.items()})
    )
    monkeypatch.setattr(
        past_time.store,
        "bounds_and_heads",
        _ok(
            (
                _named(dict.fromkeys(ids, _bounds(version))),
                _named(dict.fromkeys(ids, _head(version))),
                None,
            )
        ),
    )
    # The store's own ledger and probe statements run, against the recording client.
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _LEDGER_AND_SIZES)
    monkeypatch.setattr(past_time.refusal_store, "refused_sized", _REFUSED_SIZED)
    ch = RecordingCH().on("", _refusals).install(monkeypatch, "server.memory.app.past_time")
    page = await past_time.read_scope(
        ScopeQuery("o", "ns", "*", "*", "-"),
        INSTANTS,
        after=None,
        limit=users,
        stated_dates_only=False,
        rule=_LIST_RULE,
        lists=_found,
    )
    sent = [" ".join(s.sql.split()) for s in ch.calls]
    assert len(sent) == statements, sent
    assert "FROM loom.erasure_requests" in sent[0] and "FROM loom.memory_refusals" in sent[0]
    assert all("FROM loom.erasure_requests" not in s for s in sent[1:])
    refused = [k for k, answer in page.answers.items() if answer.refused]
    assert refused == ([deleted] if holders else [])
    assert [k for k, a in page.answers.items() if a.serves_value] == [
        k for k in ids if k not in refused
    ]


async def test_the_read_answers_when_every_statement_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(monkeypatch, "none")
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k", "k"], INSTANTS)
    assert list(read.answers) == ["k"]
    assert read.answers["k"].verdict == "no_recorded_assertion"
    assert read.coverage.namespace == "ns" and read.coverage.todays == ["access"]


_MIRROR = "acl-0123456789abcdef01234567"


async def test_a_read_shown_under_its_collection_names_the_collection_in_its_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the coverage of a read made in a mirror names the mirror."""
    _stub(monkeypatch, "none")
    read = await past_time.read_keys(
        "o", _MIRROR, ("a", "-", "-"), ["k"], INSTANTS, shown="ns", admitted=True
    )
    assert read.coverage.namespace == "ns"
    assert _MIRROR not in read.coverage.model_dump_json()
    unshown = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert read.coverage == unshown.coverage


@pytest.mark.parametrize("high", [False, True])
async def test_a_past_read_by_id_of_a_per_item_decision_never_names_its_mirror(
    monkeypatch: pytest.MonkeyPatch, high: bool
) -> None:
    """A per-item decision lives in its collection's mirror, which a read by id at another
    time reads once the list of the item it governs from admits the caller. Fails when the
    answer, its coverage included, names the mirror, or a `high` version's audit row is
    filed under it or written without the entry of the item, which leaves the row to
    every reader of the collection."""
    from server.core import audit_label
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, read_filters_bound
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app import decision_mirror, handlers, id_namespace, read_receipts
    from server.observability import audit

    version = INSTANTS.record_ns - 1
    _stub(monkeypatch, "none", served=True)
    row = _row(version, namespace=_MIRROR, memory_type="decision")
    audited: list[tuple[str, list[dict[str, Any]]]] = []
    item = "chat://o/general/1700000000.000100#source-1"

    async def versions_at(*_a: Any, **_k: Any) -> dict[Any, list[MemoryRow]]:
        return {KEY: [row]}

    async def version_rows(*_a: Any, **_k: Any) -> dict[Any, MemoryRow]:
        return {(KEY, version): row}

    async def bounds_and_heads(*_a: Any, **_k: Any) -> Any:
        # The key under the mirror, the name its version is stored under.
        return (
            {KEY: {_MIRROR: _bounds(version, high=high)}},
            {KEY: {_MIRROR: _head(version)}},
            None,
        )

    async def held_by_none(*_a: Any, **_k: Any) -> None:
        return None

    async def collection_of_id(org: str, memory_id: str) -> tuple[str, str]:
        return "ns", _MIRROR

    async def key_of_id(org: str, namespace: str, memory_id: str, *, live: bool) -> Any:
        assert (namespace, live) == (_MIRROR, True)
        return KEY

    async def admitted_item(org: str, collection: str, mirror: str, key: str) -> str:
        assert (collection, mirror, key) == ("ns", _MIRROR, KEY[3])
        return item

    async def emit_many(event: str, *, namespace: str, subjects: Any, **_: Any) -> None:
        assert event == "memory.sensitive_read"
        audited.append((namespace, subjects))

    monkeypatch.setattr(past_time.store, "versions_at", versions_at)
    monkeypatch.setattr(past_time.store, "version_rows", version_rows)
    monkeypatch.setattr(past_time.store, "bounds_and_heads", bounds_and_heads)
    monkeypatch.setattr(past_time, "key_of_id", key_of_id)
    monkeypatch.setattr(audit, "emit_many", emit_many)
    monkeypatch.setattr(id_namespace, "namespace_for_id", held_by_none)
    monkeypatch.setattr(handlers, "_history_namespace_of_id", held_by_none)
    monkeypatch.setattr(decision_mirror, "collection_of_id", collection_of_id)
    monkeypatch.setattr(decision_mirror, "admitted_item", admitted_item)
    asked = MemoryGetByIdInput(org="o", memory_id=_MEMORY_ID, as_of=_ASKED)
    token = read_receipts._notes.set(read_receipts._Bag())
    try:
        with read_filters_bound(None, WHOLE_NAMESPACE):
            out = await handlers._memory_get_by_id_at(asked, INSTANTS)
    finally:
        read_receipts._notes.reset(token)
    assert (out.found, out.verdict, out.namespace, out.access) == (True, "value", "ns", "per_item")
    assert out.coverage is not None and out.coverage.namespace == "ns"
    assert _MIRROR not in out.model_dump_json()
    subject = {
        "memory_key": KEY[3],
        "memory_id": str(row.memory_id),
        "version": version,
        # the item's entry: the collection's shadow, no label set, the item in the mirror
        # by the keyed hash of its address
        audit_label.FIELD: [
            {
                "namespace": "ns~derived",
                "input_namespaces": [],
                "label_set_id": 0,
                "reach_removed": [],
                "items": [
                    {
                        "mirror": _MIRROR,
                        "address_hmac": decision_mirror.item_hmac(_MIRROR, item),
                    }
                ],
            }
        ],
    }
    assert audited == ([("ns", [subject])] if high else [])


# ------------------------------------------------------------------ an id's namespaces


@pytest.mark.parametrize(("held", "served"), [(3, 3), (15, 15), (16, 0), (40, 0)])
async def test_an_id_held_by_the_cap_of_namespaces_answers_as_held_by_none(
    held: int, served: int
) -> None:
    """The caller's reach is checked after the statement, so a list cut at the cap could
    leave out the one namespace the caller reaches: the read then finds no namespace."""
    from server.memory.store import past_time as store

    class _CH:
        async def query_all(self, _sql: str, params: dict[str, Any]) -> list[dict[str, str]]:
            assert params["cap"] == store.NAMESPACES_PER_ID == 16
            return [{"namespace": f"ns-{i:02d}"} for i in range(min(held, params["cap"]))]

    found = await store.namespaces_of_id(
        "o",
        "00000000-0000-0000-0000-00000000000a",
        ch=_CH(),  # type: ignore[arg-type]
    )
    assert len(found) == served


# ------------------------------------------------------------------ a bulk read of no keys


async def test_a_bulk_read_of_no_keys_at_another_time_carries_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every answer to a request with a time field carries the coverage block. The wire
    model refuses an empty key list, so the case is an in-process caller's: its answer
    carries the block too, since a client reads a missing block as not answered."""
    from pydantic import ValidationError

    from server.memory.api.models_bulk import MemoryBulkGetInput
    from server.memory.app.query import handle_memory_bulk_get

    _stub(monkeypatch, "none")
    asked = datetime(2024, 3, 1, tzinfo=UTC)
    identity = {"org": "o", "namespace": "ns", "agent": "a"}
    with pytest.raises(ValidationError):
        MemoryBulkGetInput(**identity, memory_keys=[], known_as_of=asked)
    blank = MemoryBulkGetInput(**identity, memory_keys=["k"], known_as_of=asked)
    out = await handle_memory_bulk_get(blank.model_copy(update={"memory_keys": []}))
    assert out.results == {} and out.missing == []
    assert out.coverage is not None and out.coverage.namespace == "ns"
    assert out.coverage.clock == "record" and out.coverage.known_as_of == asked


# ------------------------------------------------------------------ the authority's heads


async def test_under_the_postgres_authority_the_heads_are_read_inside_the_callers_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The authority's heads are read for the exact keys asked, inside the caller's read
    scope and under its label scope of the namespace, which names the shadows it reads,
    each key's head under each name (`pg_memory.key_heads_by_name`, which
    `tests/integration/test_past_time_heads_pg.py` runs on a Postgres); a deleted head
    answers as one. Fails when the read gets no read scope, so a token narrowed to one
    user would get a head, and a history, of another's key."""
    from server.core.label_scope import LabelScope
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.store import past_time as store

    asked: list[Any] = []

    async def _served(org: str, ids: Any, *, label: Any, scope: Any) -> dict[Any, Any]:
        asked.append((org, list(ids), label, scope))
        return {
            ("ns", key): {
                "memory_id": "00000000-0000-0000-0000-00000000000a",
                "org": org,
                "namespace": "ns",
                "agent": key[0],
                "user_id": key[1],
                "session_id": key[2],
                "memory_key": key[3],
                "memory_type": "semantic",
                "value": "v",
                "confidence": 1.0,
                "version": 7,
                "pinned": False,
                "created_at": NOW - timedelta(days=1),
                "tombstoned_at": NOW,
            }
            for key in ids
        }

    async def _no_bounds(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(store.pg, "enabled", lambda: True)
    monkeypatch.setattr(store.pg_memory, "key_heads_by_name", _served)
    monkeypatch.setattr(store, "_bounds", _no_bounds)
    scope = ReadFilters(scope="own_user", user_id="u-1", session_id=None)
    ids = [("a", "u-1", "s-1", "mine")]
    _, heads, registration = await store.bounds_and_heads("o", "ns", ids, 8, scope=scope)
    assert registration is None  # no memory window applies under the authority
    assert asked == [("o", ids, LabelScope(targets=("ns",)), scope)]
    assert heads == {ids[0]: {"ns": Head(7, NOW, None, NOW - timedelta(days=1), "active")}}


async def test_under_the_postgres_authority_the_heads_read_no_requested_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The version an open publication request lets its holder read is no head of a read
    at another time: the ClickHouse heads leg renders the history's table, which reads none,
    so the Postgres authority's heads are read with none either. Fails when the request's
    requested rows reach `pg_memory.key_heads_by_name`, where a holder's read by key, or
    `memory.history`, would answer `pending` for a key ClickHouse drops."""
    from server.core import label_scope, naming
    from server.core.label_scope import LabelScope, RequestedRow
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store

    asked = RequestedRow("00000000-0000-0000-0000-00000000000b", 9, "c" * 64, "ns")
    requesting = LabelScope(targets=("ns",), org="o", requested={naming.shadow_of("ns"): (asked,)})

    async def _load(org: str, targets: Any) -> LabelScope:
        return requesting

    labels: list[LabelScope] = []

    async def _served(org: str, ids: Any, *, label: LabelScope, scope: Any) -> dict[Any, Any]:
        labels.append(label)
        return {}

    async def _no_bounds(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(label_scope, "_loader", _load)
    monkeypatch.setattr(store.pg, "enabled", lambda: True)
    monkeypatch.setattr(store.pg_memory, "key_heads_by_name", _served)
    monkeypatch.setattr(store, "_bounds", _no_bounds)
    ids = [("a", "-", "-", "k")]
    await store.bounds_and_heads("o", "ns", ids, 8, scope=WHOLE_NAMESPACE)
    assert [label.requested for label in labels] == [{}]


# ------------------------------------------------------------------ a list at another time


def test_list_served_statuses_from_flags() -> None:
    """The list's served set is every status but `rejected`, less the three a flag asks
    for: a set that served `rejected`, or hid `duplicate` under its flag, fails."""
    from server.memory.domain.past_time import list_served_statuses

    assert set(list_served_statuses()) == {"active", "conflicted", "tombstoned"}
    for flag, status in (
        ("include_duplicates", "duplicate"),
        ("include_superseded", "superseded"),
        ("include_proposed", "proposed"),
    ):
        assert set(list_served_statuses(**{flag: True})) == {
            "active",
            "conflicted",
            "tombstoned",
            status,
        }
    every = list_served_statuses(
        include_duplicates=True, include_superseded=True, include_proposed=True
    )
    assert "rejected" not in every and len(every) == 6


_LIST_RULE = past_time.ReadRule(("active",), ("active",), expiry_applies=False)


def _found(answer: past_time.KeyAnswer) -> bool:
    """What a list with no content filter lists."""
    return answer.found


async def _page(
    limit: int = 10, after: Any = None, lists: Callable[[past_time.KeyAnswer], bool] = _found
) -> past_time.PastPage:
    from server.memory.store.past_time import ScopeQuery

    return await past_time.read_scope(
        ScopeQuery("o", "ns", "a", "-", "-"),
        INSTANTS,
        after=after,
        limit=limit,
        stated_dates_only=False,
        rule=_LIST_RULE,
        lists=lists,
    )


def _stub_page(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    """A scope that holds one served key, with `failing` raising."""
    _stub(monkeypatch, failing, served=True)
    version = INSTANTS.record_ns - 1

    async def _keys(*_a: Any, **_k: Any) -> Any:
        if failing == "keys_at":
            raise _Down(failing)
        return [past_time.store.ReducedKey(KEY, version, False)]

    monkeypatch.setattr(past_time.store, "keys_at", _keys)


async def test_list_fence_read_failure_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The erasure ledger is read after the page's content: when that read fails the
    list fails, and no entry read before it is returned."""
    _stub_page(monkeypatch, "ledger")
    with pytest.raises(_Down, match="ledger"):
        await _page()


@pytest.mark.parametrize(
    "failing", ["admit", "keys_at", "versions_at", "version_rows", "bounds_and_heads", "refusals"]
)
async def test_list_store_failure_mid_page_is_503_no_partial(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """The barrier and each statement of a page failing in turn fail the list: a page
    built from the statements that succeeded would be a partial answer."""
    _stub_page(monkeypatch, failing)
    with pytest.raises(_Down, match=failing):
        await _page()


async def test_a_page_names_its_keys_behind_the_delivery_barrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a write answers at its commit, before ClickHouse's
    history holds its version. A page waits at the barrier a read by key and a read by
    id wait at, once, then names its keys with sequential consistency. Fails when the
    keys are named before the barrier: the history holds no version of the key yet,
    and the page lists a scope that was written a moment ago as empty."""
    from server.core.ch import sequential_reads_active
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    _stub_page(monkeypatch, "none")
    version = INSTANTS.record_ns - 1
    delivered: list[tuple[str, list[str], int]] = []

    async def _admit(org: str, namespaces: list[str], *, owed: int, **_kw: object) -> bool:
        delivered.append((org, namespaces, owed))
        return True

    async def _keys(*_a: Any, **_k: Any) -> Any:
        # ClickHouse holds the version once the barrier's wait has ended.
        if not (delivered and sequential_reads_active()):
            return []
        return [past_time.store.ReducedKey(KEY, version, False)]

    monkeypatch.setattr(pg_validation, "admit", _admit)
    monkeypatch.setattr(past_time.store, "keys_at", _keys)
    page = await _page()
    assert page.listed == (KEY,)
    assert delivered == [("o", ["ns"], pg_memory.MEMORY_ROW)]


async def test_a_list_page_judges_each_key_as_a_read_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page's key answers with the list's rule: a version of a status the list does
    not serve is `withdrawn`, where a read by key at the record time serves it."""
    _stub_page(monkeypatch, "none")
    page = await _page()
    assert [a.verdict for a in page.answers.values()] == ["value"] and not page.more
    version = INSTANTS.record_ns - 1
    proposed = {KEY: [_row(version, status="proposed")]}

    async def _versions(*_a: Any, **_k: Any) -> Any:
        return proposed

    monkeypatch.setattr(past_time.store, "versions_at", _versions)
    judged: list[str] = []

    def _judged(answer: past_time.KeyAnswer) -> bool:
        judged.append(answer.verdict)
        return answer.found

    page = await _page(lists=_judged)
    # The key is judged `withdrawn` and not listed; a page keeps no answer it neither
    # lists nor counts.
    assert judged == ["withdrawn"] and (page.listed, page.answers) == ((), {})
    by_key = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert by_key.answers["k"].verdict == "value"


async def test_a_page_counts_its_gaps_and_only_the_entries_it_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key whose head is above its history is left out and counted under `pending`;
    a page that listed it, or dropped the count, fails."""
    _stub_page(monkeypatch, "none")
    version = INSTANTS.record_ns - 1
    behind = (_named({KEY: _bounds(version)}), _named({KEY: _head(version + 5)}), None)

    async def _bounds_and_heads(*_a: Any, **_k: Any) -> Any:
        return behind

    monkeypatch.setattr(past_time.store, "bounds_and_heads", _bounds_and_heads)
    page = await _page()
    assert [a.found for a in page.answers.values()] == [False]
    assert page.listed == ()
    coverage = page.coverage(INSTANTS, "ns")
    assert [(g.reason, g.count) for g in coverage.gaps] == [("pending", 1)]
    assert not coverage.complete


_CUT = ("a", "-", "-", "cut")


def _a_head_with_no_history(
    monkeypatch: pytest.MonkeyPatch, fence: past_time.Fence
) -> list[tuple[Any, ...]]:
    """A scope whose key `cut` holds a head and no history row, under `fence`; what
    each read of those heads asked for is appended to the list returned."""
    asked: list[tuple[Any, ...]] = []

    async def _heads(_query: Any, record_ns: int, **kw: Any) -> Any:
        asked.append((record_ns, kw["after"], kw["up_to"]))
        return {_CUT: _head(INSTANTS.record_ns - 1)}

    async def _fence(*_a: Any, **_k: Any) -> past_time.Fence:
        return fence

    monkeypatch.setattr(past_time.store, "heads_behind", _heads)
    monkeypatch.setattr(past_time, "_fence", _fence)
    return asked


async def test_a_page_counts_a_head_the_history_holds_no_row_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key whose first write was cut off before its history row is named by no
    reduction of the history. The page reads the heads with no history over the keys
    it covers and counts the key under `pending`; a page that says it is complete
    while it leaves the key out fails."""
    _stub_page(monkeypatch, "none")
    asked = _a_head_with_no_history(monkeypatch, past_time.Fence())
    page = await _page()
    assert page.listed == (KEY,) and _CUT not in page.answers
    coverage = page.coverage(INSTANTS, "ns")
    assert [(g.reason, g.count) for g in coverage.gaps] == [("pending", 1)]
    assert not coverage.complete
    # The page ended the scope: it covers every key after its position.
    assert asked == [(INSTANTS.record_ns, None, None)]


async def test_a_head_with_no_history_under_an_erasure_is_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The erasure fence is read after the heads: a key it drops answers as one that
    never existed, so the page counts no gap for it."""
    _stub_page(monkeypatch, "none")
    _a_head_with_no_history(monkeypatch, past_time.Fence(whole=True))
    page = await _page()
    assert page.behind == ()
    assert page.coverage(INSTANTS, "ns").gaps == []


@pytest.mark.parametrize("postgres", [False, True])
async def test_the_heads_with_no_history_are_read_in_one_statement(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """The statement reads the live heads of the scope between the page's two
    positions and leaves out each key the history holds a row of. It reads
    ClickHouse's head table under either authority."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.past_time import ScopeQuery
    from tests.unit.ch_fake import RecordingCH

    monkeypatch.setattr(past_time.store, "heads_behind", _HEADS_BEHIND)
    row = {
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "cut",
        "newest": 7,
        "first_write": NOW,
        "head_tombstoned_at": None,
        "head_expires_at": None,
        "newest_state": ("", "active"),
    }
    ch = RecordingCH().on("FROM loom.memory FINAL", [row])
    query = ScopeQuery("o", "ns", "a", "*", "*", prefix="c")

    async def read() -> Any:
        return await past_time.store.heads_behind(
            query,
            INSTANTS.record_ns,
            scope=WHOLE_NAMESPACE,
            after=("a", "-", "-", "b"),
            up_to=("a", "-", "-", "d"),
            since_s=0,
            margin_s=0,
            ch=ch,  # type: ignore[arg-type]
        )

    monkeypatch.setattr(past_time.store.pg, "enabled", lambda: postgres)
    assert await read() == {_CUT: Head(7, None, None, NOW, "active")}
    (sent,) = ch.calls
    sql = " ".join(sent.sql.split())
    assert "tombstoned_at IS NULL" in sql and "LIMIT {page:UInt32}" in sql
    # Judged under each name apart: another name's history of the key stands for no head.
    assert (
        "(namespace, agent, user_id, session_id, memory_key) NOT IN ( "
        "SELECT namespace, agent, user_id, session_id, memory_key FROM loom.memory_versions"
    ) in sql
    # The scope and the two positions bound the heads and the history alike.
    assert sql.count("startsWith(memory_key, {prefix:String})") == 2
    assert sql.count("memory_key > {c_key:String}") == 2
    assert sql.count("memory_key <= {e_key:String}") == 2
    assert (sent.params["c_key"], sent.params["e_key"]) == ("b", "d")
    assert sent.params["page"] == past_time.store.HEADS_BEHIND_MAX
    # The set of the history's keys is no key condition: built as one, it costs thirty
    # times the statement's time on a scope of 150,000 keys.
    assert sql.endswith("SETTINGS use_index_for_in_with_subqueries = 0")


def _list_input(**fields: Any) -> Any:
    from server.memory.api.models_crud import MemoryListInput

    return MemoryListInput(**{"org": "o", "namespace": "ns", "agent": "a", **fields})


def test_a_cursor_reads_back_the_record_time_and_position_of_its_request() -> None:
    """A continuation reads the first page's record time, also when the request named
    none, and reports `record_defaulted` as the first page did; a cursor that carried
    a scope or let the record time drift would fail this."""
    from server.core.cursors import encode_bound_cursor
    from server.core.past_time import bound_time
    from server.memory.app import past_time_list

    world = datetime(2020, 1, 1, tzinfo=UTC)
    first = past_time_list.asked(_list_input(as_of=world))
    assert first is not None and first[1] is None and first[0].record_defaulted
    k = first[0].record_ns
    cursor = encode_bound_cursor(
        past_time_list._cursor_scope(_list_input(as_of=world)),
        bound_time(k),
        past_time_list._sealed(("a", "-", "-", "k7")),
    )
    again = past_time_list.asked(_list_input(as_of=world, cursor=cursor, limit=7))
    assert again is not None
    instants, after = again
    assert (instants.record_ns, after) == (k, ("a", "-", "-", "k7"))
    assert instants.clock == "world" and instants.record_defaulted


def test_a_later_page_resolves_as_the_first_page_did() -> None:
    """With `as_of` alone the first page reads at its own now, which is settled. A later
    page reads that instant moments after and resolves to the same instants, so its
    coverage is the first page's: a page that took the cursor's time for a record time
    the request named would call it unsettled, add a `pending` gap and answer
    `complete: false`. A record time the request names inside the settle window is
    unsettled on every page."""
    from server.core.cursors import encode_bound_cursor
    from server.core.past_time import bound_time
    from server.memory.app import past_time_list

    def cursor_of(asked_with: dict[str, Any], instants: Instants) -> str:
        return encode_bound_cursor(
            past_time_list._cursor_scope(_list_input(**asked_with)),
            bound_time(instants.record_ns),
            past_time_list._sealed(KEY),
        )

    def coverage_of(instants: Instants) -> Any:
        return past_time._coverage(
            instants, "ns", [], history=past_time.HistoryStart(), window=None
        )

    world = {"as_of": datetime(2020, 1, 1, tzinfo=UTC)}
    first = past_time_list.asked(_list_input(**world))
    assert first is not None and first[0].settled
    later = past_time_list.asked(_list_input(**world, cursor=cursor_of(world, first[0])))
    assert later is not None and later[0] == first[0]
    assert coverage_of(later[0]) == coverage_of(first[0])
    assert coverage_of(later[0]).complete and coverage_of(later[0]).gaps == []

    named = {"known_as_of": datetime.now(UTC) - timedelta(seconds=1)}
    first = past_time_list.asked(_list_input(**named))
    assert first is not None and not first[0].settled
    later = past_time_list.asked(_list_input(**named, cursor=cursor_of(named, first[0])))
    assert later is not None and later[0] == first[0]
    cov = coverage_of(later[0])
    assert (cov.complete, cov.precision.settled) == (False, False)
    assert [g.reason for g in cov.gaps] == ["pending"]


@pytest.mark.parametrize(
    "other",
    [
        {},  # no time field
        {"as_of": datetime(2020, 1, 2, tzinfo=UTC)},  # another instant
        {"as_of": datetime(2020, 1, 1, tzinfo=UTC), "prefix": "p/"},  # another filter
        {"as_of": datetime(2020, 1, 1, tzinfo=UTC), "namespace": "other"},
        {"as_of": datetime(2020, 1, 1, tzinfo=UTC), "user_id": "u2"},
        {"as_of": datetime(2020, 1, 1, tzinfo=UTC), "include_proposed": True},
    ],
)
def test_cursor_needs_its_time_fields_and_filters(other: dict[str, Any]) -> None:
    """A cursor is refused with no time field, another instant, another filter or
    another scope: accepted, it would page one request's position through another's."""
    import json

    from server.core.cursors import encode_bound_cursor
    from server.core.errors import ValidationError
    from server.memory.app import past_time_list

    issued_for = _list_input(as_of=datetime(2020, 1, 1, tzinfo=UTC))
    cursor = encode_bound_cursor(
        past_time_list._cursor_scope(issued_for), NOW, past_time_list._sealed(KEY)
    )
    with pytest.raises(ValidationError, match="cursor is not one this op issued"):
        past_time_list.asked(_list_input(**{**other, "cursor": cursor}))
    # A position that was not sealed here is refused under the request it names.
    clear = encode_bound_cursor(
        past_time_list._cursor_scope(issued_for), NOW, json.dumps(list(KEY))
    )
    with pytest.raises(ValidationError, match="cursor is not one this op issued"):
        past_time_list.asked(_list_input(as_of=datetime(2020, 1, 1, tzinfo=UTC), cursor=clear))


def test_a_cursor_does_not_outlive_the_root_it_was_sealed_under(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cursor issued under one root secret is refused as the caller's error once the
    root is another, also while the old root is kept as the previous one: only the
    caller holds a cursor, so nothing is resealed, and the list is started again."""
    from server.core.cursors import encode_bound_cursor
    from server.core.errors import ValidationError
    from server.core.past_time import bound_time
    from server.memory.app import past_time_list
    from server.settings import settings

    world = datetime(2020, 1, 1, tzinfo=UTC)
    issued_for = _list_input(as_of=world)
    first = past_time_list.asked(issued_for)
    assert first is not None
    read_at = bound_time(first[0].record_ns)
    monkeypatch.setattr(settings, "jwt_secret", "the-root-the-cursor-was-sealed-under")
    cursor = encode_bound_cursor(
        past_time_list._cursor_scope(issued_for), read_at, past_time_list._sealed(KEY)
    )
    assert past_time_list.asked(_list_input(as_of=world, cursor=cursor)) is not None
    monkeypatch.setattr(settings, "jwt_secret", "the-root-configured-now")
    with pytest.raises(ValidationError, match="cursor is not one this op issued"):
        past_time_list.asked(_list_input(as_of=world, cursor=cursor))
    # A position sealed under the old root is refused under a MAC of the new one too.
    resigned = encode_bound_cursor(
        past_time_list._cursor_scope(issued_for), read_at, _cursor_position(cursor)
    )
    with pytest.raises(ValidationError, match="cursor is not one this op issued"):
        past_time_list.asked(_list_input(as_of=world, cursor=resigned))


def _cursor_position(cursor: str) -> str:
    """The sealed position a cursor carries, as it was sealed."""
    import base64

    return base64.urlsafe_b64decode(cursor.encode()).decode().split("|", 2)[2]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("offset", 5),
        ("sort_by", "score"),
        ("quotas", {"semantic": 2}),
        ("count_only", True),
        ("known_version", "12"),
        ("include_tombstoned", True),
        ("contains", "word"),
    ],
)
def test_unsupported_options_refused_with_time_field(field: str, value: Any) -> None:
    """Each argument only today's state answers is refused beside a time field, by
    name; silently ignoring one would answer another question than the one asked."""
    from server.core.errors import PastTimeUnsupportedError
    from server.memory.app import past_time_list

    with pytest.raises(PastTimeUnsupportedError, match=field):
        past_time_list.asked(
            _list_input(known_as_of=datetime(2020, 1, 1, tzinfo=UTC), **{field: value})
        )


def test_the_reduction_binds_every_value_and_tests_filters_on_the_head_then() -> None:
    """The statement carries no caller value as text, and a content filter is tested on
    the aggregate of the head at the bound, never on a row of any version."""
    from server.core.tag_sql import TagFilter
    from server.erasure.domain.ledger_sql import UNFINISHED_SINCE
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.domain.delete_marks import TRACE_BODY_SQL
    from server.memory.store.past_time import (
        _UNFENCED,
        HeadFilters,
        ScopeQuery,
        scope_reduction,
    )

    query = ScopeQuery(
        "o'rg",
        "n's",
        "*",
        "u'1",
        "-",
        prefix="p'/",
        head=HeadFilters(
            served=("active",),
            memory_type="semantic",
            tag_filter=TagFilter(("t'ag",), "folded_any"),
            source_trace="tr'ace",
            pinned_only=True,
        ),
    )
    sql, params = scope_reduction(
        query,
        1_000,
        scope=WHOLE_NAMESPACE,
        label=LabelScope(targets=("n's",)),
        after=("a'", "u'", "s'", "k'"),
        limit=11,
        since_s=1_700_000_000,
        margin_s=60,
        world=None,
    )
    # The fence's leg is the store's own text, with the ledger's shared predicate: the
    # users of the erasures unfinished since the read's start, less the clock margin.
    assert _UNFENCED in sql and UNFINISHED_SINCE in _UNFENCED
    assert "user_id NOT IN ( SELECT scope_value FROM loom.erasure_requests FINAL" in " ".join(
        _UNFENCED.split()
    )
    assert (params["since"], params["margin"]) == (1_700_000_000, 60)
    outer = sql.replace(_UNFENCED, "")
    # The trace filter tests the trace as its writer stored it, cut at the move marker:
    # the statement's one text beside the time zone.
    assert f"argMaxIf({TRACE_BODY_SQL}, " in outer
    assert "'" not in outer.replace("'UTC'", "").replace(TRACE_BODY_SQL, "")
    assert "agent = {agent:String}" not in sql and "user_id = {uid:String}" in sql
    where, having = outer.split("GROUP BY")[0].split("WHERE")[1], sql.split("HAVING")[1]
    for name in ("mt", "st", "tags", "served"):
        assert f"{{{name}:" in having and f"{{{name}:" not in where
    assert params["page"] == 11 and params["c_key"] == "k'" and params["prefix"] == "p'/"


def _reduction(head: Any) -> str:
    """The reduction's statement for a list with the head filters `head`, on one line."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.past_time import ScopeQuery, scope_reduction

    sql, _ = scope_reduction(
        ScopeQuery("o", "n", "*", "*", "*", head=head),
        1_000,
        scope=WHOLE_NAMESPACE,
        label=LabelScope(targets=("n",)),
        after=None,
        limit=11,
        since_s=1_700_000_000,
        margin_s=60,
        world=None,
    )
    return " ".join(sql.split())


_WRITTEN_BY_THE_BOUND = " AND created_at <= toDateTime({k_settle:UInt32}, 'UTC')"


@pytest.mark.parametrize(
    "people",
    [
        ("deploy", "Decision:Owner:ka"),
        ("decision:maker:kb",),
        # U+0130: a tag the store's case mapping folds onto a people tag.
        ("dec\u0130sion:owner:ka",),
    ],
)
def test_the_reduction_under_a_people_tag_filter_keeps_no_key_that_is_ever_high(
    people: tuple[str, ...],
) -> None:
    """A list at another time under a tag filter that names a people tag lists no key
    that is `high` in any version, so its statement names none: the term is outside the
    head test, which a key whose head rows differ passes untested, and the statement
    reads the versions written after the bound, where a later life of the key may be
    `high`. Fails when the statement names such a key, which the page would then judge
    and count, or differs from the list's own in anything else."""
    from server.core.tag_sql import TagFilter
    from server.memory.store.past_time import HeadFilters

    plain = _reduction(
        HeadFilters(served=("active",), tag_filter=TagFilter(("deploy",), "folded_any"))
    )
    for tag_filter in (
        TagFilter(people, "folded_any"),
        TagFilter(("deploy",), "folded_any", exclude=people),
    ):
        named = _reduction(HeadFilters(served=("active",), tag_filter=tag_filter))
        same_form = _reduction(
            HeadFilters(
                served=("active",),
                tag_filter=TagFilter(
                    ("deploy",), tag_filter.match, exclude=tag_filter.exclude and ("x",)
                ),
            )
        )
        assert _WRITTEN_BY_THE_BOUND in same_form and "ever_high" not in same_form
        assert named == same_form.replace(
            "AS counted_rows", "AS counted_rows, max(sensitivity = 'high') AS ever_high"
        ).replace(_WRITTEN_BY_THE_BOUND, "").replace(" ) GROUP BY", " AND NOT ever_high ) GROUP BY")
        assert named.count("ever_high") == 2
    assert "ever_high" not in plain


def test_the_reduction_under_any_other_filter_reads_no_sensitivity() -> None:
    """A list at another time whose tag filter names no people tag, one with no tag
    filter and one about a world time list a `high` key, without its people tags: their
    statement tests no sensitivity and reads the partitions written by the bound alone.
    Fails when the term a people-tag filter adds reaches another list."""
    from server.core.tag_sql import TagFilter
    from server.memory.store.past_time import HeadFilters

    for head in (
        HeadFilters(served=("active",), tag_filter=TagFilter(("deploy", "decision"), "folded_all")),
        HeadFilters(
            served=("active",),
            tag_filter=TagFilter(
                ("kind:lesson",), "folded_any", exclude=("decision:outcome-known",)
            ),
        ),
        HeadFilters(served=("active",), memory_type="decision", pinned_only=True),
        None,
    ):
        sql = _reduction(head)
        assert "sensitivity" not in sql and "ever_high" not in sql, head
        assert sql.count(_WRITTEN_BY_THE_BOUND) == 1, head
        assert "HAVING counted_rows > 0 AND (head_differs OR (" in sql, head


@pytest.mark.parametrize(
    ("asked", "withheld"),
    [
        ({"tags": ["deploy", "Decision:Owner:ka"]}, True),
        ({"tags": ["decision:maker:kb"], "tags_every": True}, True),
        ({"tags": ["dec\u0130sion:owner:ka"]}, True),
        ({"tags": ["deploy"]}, False),
        ({}, False),
    ],
)
@pytest.mark.parametrize("field", ["known_as_of", "as_of"])
async def test_a_list_at_another_time_that_names_a_people_tag_withholds_its_store_parts(
    monkeypatch: pytest.MonkeyPatch, asked: dict[str, Any], withheld: bool, field: str
) -> None:
    """A list at another time under a tag filter that names a people tag reports no store
    figures, as today's list does, about the record and about a world time. Fails when
    such a list answers the statements counted or the bytes read in `Server-Timing`, or
    when a list at another time that names no person withholds them."""
    from server.core.request_work import RequestWork, bind
    from server.memory.app import query as mq

    _stub_page(monkeypatch, "none")
    monkeypatch.setattr(mq, "_record_read_exposure", lambda *a, **k: None)
    bag = RequestWork()
    with bind(bag):
        out = await mq.handle_memory_list(
            _list_input(**{field: datetime(2020, 1, 1, tzinfo=UTC)}, **asked)
        )
    assert out.coverage is not None, "the list was read from the history"
    assert bag.store_parts_withheld is withheld


async def test_a_page_walks_versions_without_text_and_reads_it_for_the_ones_it_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk of a page's versions reads no value column, and the text is read for
    the one version each key serves: a page that read every version's whole value would
    hold up to 256 values a key in the server process."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store
    from tests.unit.ch_fake import RecordingCH

    ch = RecordingCH(strict=False)
    await store.versions_at("o", "ns", [KEY], 9, scope=WHOLE_NAMESPACE, text=False, ch=ch)
    await store.version_rows("o", "ns", [(KEY, 7)], scope=WHOLE_NAMESPACE, ch=ch)
    walk, text = (" ".join(c.sql.split()) for c in ch.calls)
    assert "'' AS value, '' AS value_text, '' AS value_json" in walk
    assert "value_json)" not in walk and " value AS " not in walk
    assert "toString(value_json) AS value_json" in text and "LIMIT" not in text
    assert ch.calls[1].params["ids"] == [(*KEY, 7)]

    _stub_page(monkeypatch, "none")
    version = INSTANTS.record_ns - 1
    asked: list[Any] = []

    async def _versions(*_a: Any, text: bool = True, **_k: Any) -> Any:
        assert text is False
        return {KEY: [_row(version, value=None), _row(version - 1, value=None)]}

    async def _whole(_o: str, _n: str, served: Any, **_k: Any) -> Any:
        asked.append(list(served))
        return {(KEY, version): _row(version, value="the text")}

    monkeypatch.setattr(past_time.store, "versions_at", _versions)
    monkeypatch.setattr(past_time.store, "version_rows", _whole)
    page = await _page()
    assert asked == [[(KEY, version)]]
    row = page.answers[KEY].row
    assert row is not None and row.value == "the text"

    async def _gone(*_a: Any, **_k: Any) -> Any:
        return {}

    # A version whose text is gone since the walk is not served, and no older one is.
    monkeypatch.setattr(past_time.store, "version_rows", _gone)
    page = await _page()
    assert (page.listed, page.answers) == ((), {})


def _stub_scope(
    monkeypatch: pytest.MonkeyPatch, held: dict[Any, str], at: Instants = INSTANTS
) -> SimpleNamespace:
    """A scope of `held` keys, each `live`, `differs` (live, with rows of its head
    version that differ in state, so it is counted as `below_precision`), `dropped` (its
    head is gone, so the head check drops it) or `behind` (its head is above its
    history, so it is left out and counted as `pending`), written just before `at`.
    Returns what the page's statements
    took: `named`, the keys each naming statement asked for; `fences`, the start and
    margin each bound; `judged`, the keys whose heads each read took; and `walked`,
    the keys whose versions each read took."""
    _stub(monkeypatch, "none")
    version = at.record_ns - 1
    sent = SimpleNamespace(named=[], fences=[], judged=[], walked=[])

    async def _keys(*_a: Any, after: Any, limit: int, **kw: Any) -> Any:
        sent.named.append(limit)
        sent.fences.append((kw["since_s"], kw["margin_s"]))
        later = [key for key in sorted(held) if after is None or key > after]
        return [
            past_time.store.ReducedKey(key, version, held[key] == "differs")
            for key in later[:limit]
        ]

    async def _versions(_o: str, _n: str, ids: Any, *_a: Any, **_k: Any) -> Any:
        assert not [key for key in ids if held[key] == "dropped"], "a dropped key was walked"
        sent.walked.append(len(ids))
        return {key: [_row(version, memory_key=key[3])] for key in ids}

    async def _whole(_o: str, _n: str, served: Any, **_k: Any) -> Any:
        return {(key, v): _row(v, memory_key=key[3]) for key, v in served}

    async def _bounds_and_heads(_o: str, _n: str, ids: Any, *_a: Any, **_k: Any) -> Any:
        sent.judged.append(len(ids))
        above = {"live": 0, "differs": 0, "behind": 5}
        heads = {key: _head(version + above[held[key]]) for key in ids if held[key] != "dropped"}
        return _named({key: _bounds(version) for key in ids}), _named(heads), None

    monkeypatch.setattr(past_time.store, "keys_at", _keys)
    monkeypatch.setattr(past_time.store, "versions_at", _versions)
    monkeypatch.setattr(past_time.store, "version_rows", _whole)
    monkeypatch.setattr(past_time.store, "bounds_and_heads", _bounds_and_heads)
    return sent


def _key(name: str) -> Any:
    return ("a", "-", "-", name)


async def _pages(limit: int) -> list[tuple[list[str], bool, list[tuple[str, int | None]]]]:
    """Every page of the stubbed scope: the keys listed, whether more follow, and the
    counted gaps."""
    out: list[tuple[list[str], bool, list[tuple[str, int | None]]]] = []
    after = None
    for _ in range(50):
        page = await _page(limit, after)
        gaps = [(g.reason, g.count) for g in page.coverage(INSTANTS, "ns").gaps]
        out.append(([key[3] for key in page.listed], page.more, gaps))
        if not page.more:
            return out
        after = page.position
    raise AssertionError("the list never ended")


@pytest.mark.parametrize("limit", [1, 2, 10])
@pytest.mark.parametrize(
    "dropped",
    [["abc"], ["abe"], ["abz"], ["abc", "abd0", "abz"], [f"abd{n:04d}" for n in range(300)]],
    ids=["first", "middle", "last", "each", "run"],
)
async def test_a_dropped_key_takes_no_place_on_a_page(
    monkeypatch: pytest.MonkeyPatch, limit: int, dropped: list[str]
) -> None:
    """The pages of a scope that holds dropped keys, before its first entry, between
    two, after its last and in a long run, are the pages of the same scope without
    them: the entries, whether more follow, and the counts of the keys a gap left out.
    A page that gave a dropped key a place would be short, or would say more follow
    when none does, which names the dropped key to a caller who narrows a prefix."""
    live = {_key(name): "live" for name in ("abd", "abf", "abg", "abh")}
    live |= {_key("abda"): "behind", _key("abi"): "behind"}
    _stub_scope(monkeypatch, live)
    without = await _pages(limit)
    assert [key for keys, _, _ in without for key in keys] == ["abd", "abf", "abg", "abh"]
    assert sum(count or 0 for _, _, gaps in without for _, count in gaps) == 2
    _stub_scope(monkeypatch, live | {_key(name): "dropped" for name in dropped})
    assert await _pages(limit) == without


async def test_a_run_of_dropped_keys_is_passed_in_reads_that_grow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page of one entry behind 1,000 dropped keys names the scope twice: the two
    keys a page of one reads first, then as many as one statement may, since the
    statement costs the scope's rows whatever it returns. The heads of the keys named
    are read in runs that each hold four times the keys of the one before: a read for
    each dropped key would send a thousand statements. The head check drops a key
    before its versions are read, and past the run the two keys the page needs are
    walked, not every live key that was named."""
    held = {_key(f"a{n:04d}"): "dropped" for n in range(1_000)}
    held |= {_key(f"b{n:04d}"): "live" for n in range(5_000)}
    sent = _stub_scope(monkeypatch, held)
    page = await _page(limit=1)
    assert ([key[3] for key in page.listed], page.more) == (["b0000"], True)
    assert sent.named == [2, past_time._READ_KEYS_MAX]
    assert sent.judged == [2, 8, 32, 128, 512, 2048]
    assert sent.walked == [0, 0, 0, 0, 0, 2]
    assert list(page.answers) == [_key("b0000")]
    # Every naming binds the one start of the request, for the fence the statement applies.
    assert len(set(sent.fences)) == 1
    # A run longer than one statement names: no read is above the cap, and the page
    # after the last entry is empty with no cursor.
    held |= {_key(f"d{n:05d}"): "dropped" for n in range(20_000)}
    sent = _stub_scope(monkeypatch, held)
    last = await _page(limit=1, after=_key("b4999"))
    assert (last.listed, last.more, last.answers) == ((), False, {})
    assert sent.named == [2, *[past_time._READ_KEYS_MAX] * 5]
    assert max(sent.judged) == past_time._READ_KEYS_MAX
    assert sum(sent.judged) == 20_000 and not any(sent.walked)


async def test_keys_a_page_walks_and_does_not_list_widen_the_next_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where the keys a read walks are left out by the rule, the next read walks four
    times as many, so a page is found in a number of reads that grows with the
    logarithm of the keys between its entries; a walk held at the keys the page still
    needs would name the scope again for every few keys. No walk reads more keys than
    the page may still judge."""
    held = {_key(f"a{n:04d}"): "behind" for n in range(999)}
    held |= {_key("b"): "live", _key("c"): "live"}
    sent = _stub_scope(monkeypatch, held)
    page = await _page(limit=1)
    assert ([key[3] for key in page.listed], page.more) == (["b"], True)
    assert sent.walked == [2, 8, 32, 128, 512, 319]
    assert sent.named == [2, past_time._READ_KEYS_MAX]
    # The page ends at its entry: the 999 keys before it are counted on it.
    assert [(g.reason, g.count) for g in page.coverage(INSTANTS, "ns").gaps] == [("pending", 999)]


async def test_a_page_ends_after_the_keys_it_may_judge_without_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page judges at most `_UNLISTED_KEYS_MAX` keys that it does not list. When a
    further key follows them the page ends with the entries it found, which may be
    none, and a cursor after the last key it judged: one request then reads a bounded
    part of a scope whose keys the world time or a filter leaves out, where a request
    that read on to its `limit` would walk the whole scope and fail with no cursor.
    The keys each page left out are counted on it once."""
    most = past_time._UNLISTED_KEYS_MAX
    held = {_key(f"a{n:04d}"): "behind" for n in range(2 * most + 500)}
    held |= {_key("b"): "live"}
    sent = _stub_scope(monkeypatch, held)
    first = await _page(limit=1)
    assert (first.listed, first.more, first.position) == ((), True, _key(f"a{most - 1:04d}"))
    # The keys it may leave out, the entry it asked for and the key that follows them.
    assert sum(sent.walked) == most + 2 and max(sent.judged) <= past_time._READ_KEYS_MAX
    pages = await _pages(limit=1)
    assert [(keys, more) for keys, more, _ in pages] == [([], True), ([], True), (["b"], False)]
    assert [gaps for _, _, gaps in pages] == [
        [("pending", most)],
        [("pending", most)],
        [("pending", 500)],
    ]
    # A scope that ends with the last key a page may judge has no further page.
    _stub_scope(monkeypatch, {_key(f"a{n:04d}"): "behind" for n in range(most)})
    last = await _page(limit=1)
    assert (last.listed, last.more, last.position) == ((), False, None)


@pytest.mark.parametrize("limit", [1, 2, 10])
@pytest.mark.parametrize(
    "dropped",
    [["abc"], ["abda0"], ["abe"], ["abz"], ["abc", "abda0", "abe", "abz"]],
    ids=["first", "at the bound", "middle", "last", "each"],
)
async def test_a_dropped_key_does_not_move_where_a_bounded_page_ends(
    monkeypatch: pytest.MonkeyPatch, limit: int, dropped: list[str]
) -> None:
    """With a page bounded at one key judged and not listed, the pages of a scope that
    holds dropped keys are the pages of the same scope without them: a dropped key
    counts toward no bound, and one that follows the last key a page may judge leaves
    no cursor. The keys are dropped by the head check and, in a second scope, by the
    fence after their versions are read: there each key is under its own user, in the
    order of the names, so a key of a user under erasure sits where the head check
    dropped it."""
    monkeypatch.setattr(past_time, "_UNLISTED_KEYS_MAX", 1)
    live = {_key(name): "live" for name in ("abd", "abf", "abg", "abh")}
    live |= {_key("abda"): "behind", _key("abi"): "behind", _key("abj"): "behind"}
    _stub_scope(monkeypatch, live)
    without = await _pages(limit)
    assert [key for keys, _, _ in without for key in keys] == ["abd", "abf", "abg", "abh"]
    assert sum(count or 0 for _, _, gaps in without for _, count in gaps) == 3
    assert [] in [keys for keys, _, _ in without]
    _stub_scope(monkeypatch, live | {_key(name): "dropped" for name in dropped})
    assert await _pages(limit) == without
    names = sorted([key[3] for key in live] + dropped)
    user = {name: f"U{n:02d}" for n, name in enumerate(names)}
    fenced = {("a", user[key[3]], "-", key[3]): state for key, state in live.items()}
    _stub_scope(monkeypatch, fenced | {("a", user[name], "-", name): "live" for name in dropped})

    async def _ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        # The erasure names each user in another case than the rows hold.
        return [("user_id", user[name].lower()) for name in dropped], [[] for _ in probes]

    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _ledger)
    assert await _pages(limit) == without


async def test_keys_the_fence_drops_after_the_walk_widen_the_next_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key of a user whose erasure names the id in another case than the rows is
    walked and then dropped by the fence. A run of 1,000 such keys widens each walk
    fourfold, as a run the rule leaves out does; a walk that grew only from the keys
    that are not dropped would stay at the two keys the page needs and send a round of
    statements for every two keys. The dropped keys are on no page and under no count."""
    held = {("a", "Bob", "-", f"a{n:04d}"): "live" for n in range(1_000)}
    listed = [("a", "Carol", "-", "b"), ("a", "Carol", "-", "c")]
    sent = _stub_scope(monkeypatch, held | dict.fromkeys(listed, "live"))

    async def _ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        return [("user_id", "bob")], [[] for _ in probes]

    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _ledger)
    page = await _page(limit=1)
    assert (page.listed, page.more) == ((listed[0],), True)
    assert sent.walked == [2, 8, 32, 128, 512, 320]
    assert sent.named == [2, past_time._READ_KEYS_MAX]
    assert list(page.answers) == [listed[0]]
    assert page.coverage(INSTANTS, "ns").gaps == []


async def test_a_page_holds_no_row_of_a_key_it_does_not_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A list with a world time tests its content filters on each key's version after
    its text is read. Over a scope of 900 found keys that the filter turns down, the
    page keeps none of their answers, and of a key it counts and does not list it keeps
    the answer with no row: a page that kept each would hold the text of every key it
    judged until the response. A key whose head's rows differ is found with its text,
    turned down by the filter and counted, so its answer is one that had a row."""
    held = {_key(f"a{n:04d}"): "live" for n in range(900)}
    held |= {_key(f"b{n:04d}"): "behind" for n in range(50)}
    differing = [_key(f"b{n:04d}") for n in range(50, 53)]
    held |= dict.fromkeys(differing, "differs")
    held |= {_key("c"): "live"}
    _stub_scope(monkeypatch, held)

    def _named_c(answer: past_time.KeyAnswer) -> bool:
        return answer.found and answer.row is not None and answer.row.memory_key == "c"

    page = await _page(limit=1, lists=_named_c)
    assert (page.listed, page.more) == ((_key("c"),), False)
    unlisted = [answer for key, answer in page.answers.items() if key not in page.listed]
    assert len(unlisted) == 53 and not [answer for answer in unlisted if answer.row is not None]
    for key in differing:
        answer = page.answers[key]
        assert (answer.verdict, answer.row, answer.gaps) == ("value", None, {"below_precision"})
    assert [(g.reason, g.count) for g in page.coverage(INSTANTS, "ns").gaps] == [
        ("pending", 50),
        ("below_precision", 3),
    ]


async def test_a_fence_over_the_namespace_ends_the_page_at_its_first_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under an erasure that may cover the namespace every key is dropped, so the page
    is empty after one read; reading on would walk the whole scope to list nothing."""
    sent = _stub_scope(monkeypatch, {_key(f"k{n:03d}"): "live" for n in range(500)})

    async def _ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        return [("namespace", "ns")], [[] for _ in probes]

    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _ledger)
    page = await _page(limit=5)
    assert (page.listed, page.more, page.answers, sent.named) == ((), False, {}, [6])


@pytest.mark.parametrize(
    "erasure", [("user_id", "bob"), ("namespace", "ns")], ids=["user", "namespace"]
)
async def test_an_erasure_that_lands_between_two_reads_of_a_page_fences_the_whole_page(
    monkeypatch: pytest.MonkeyPatch, erasure: tuple[str, str]
) -> None:
    """A page of two runs of keys reads the ledger after each. An erasure the second
    read holds and the first did not fences the entries the first run listed too: the
    page is the one the same scope answers when the erasure was there from the start,
    in its entries, its counts and whether more follow. A page that kept what it had
    gathered would serve a key of the erased user, and under an erasure of the
    namespace would return that key and say the list ended. A page of one run reads
    the ledger once."""
    held = {
        ("a", "Bob", "-", "k1"): "live",
        ("a", "Carol", "-", "k2"): "behind",
        ("a", "Carol", "-", "k3"): "behind",
        ("a", "Carol", "-", "k4"): "live",
        ("a", "Carol", "-", "k5"): "live",
    }
    _stub_scope(monkeypatch, held)
    reads: list[int] = []

    def _ledger_from(landed_at: int) -> Any:
        async def _ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
            reads.append(1)
            return ([erasure] if len(reads) >= landed_at else []), [[] for _ in probes]

        return _ledger

    def _shown(page: past_time.PastPage) -> Any:
        gaps = [(g.reason, g.count) for g in page.coverage(INSTANTS, "ns").gaps]
        return page.listed, page.more, list(page.answers), gaps

    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _ledger_from(1))
    from_the_start = _shown(await _page(limit=2))
    assert ("a", "Bob", "-", "k1") not in from_the_start[0]
    reads.clear()
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _ledger_from(2))
    between = await _page(limit=2)
    assert _shown(between) == from_the_start
    assert len(reads) > 2  # the page was read again under the fence its second read held
    if erasure[0] == "namespace":
        assert _shown(between) == ((), False, [], [])
    else:
        assert between.listed == (("a", "Carol", "-", "k4"), ("a", "Carol", "-", "k5"))
    _stub_scope(monkeypatch, {key: state for key, state in held.items() if state == "live"})
    reads.clear()
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _ledger_from(2))
    one_run = await _page(limit=1)
    assert (one_run.listed, one_run.more, len(reads)) == ((("a", "Bob", "-", "k1"),), True, 1)


async def test_a_page_whose_every_reading_meets_a_new_erasure_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page of two runs of keys while the org's users are erased one after another:
    every read of the ledger holds a user the read before it lacked, so no reading of
    the page ends under one fence. The page is read a bounded number of times and the
    request is then refused with a 503 the caller retries. A page read until the
    erasures stop would send the naming statement, whose cost is the scope's, for as
    long as they arrive."""
    from server.core.errors import BackendUnavailableError

    held = {
        ("a", "Bob", "-", "k1"): "live",
        ("a", "Carol", "-", "k2"): "behind",
        ("a", "Carol", "-", "k3"): "behind",
        ("a", "Carol", "-", "k4"): "live",
        ("a", "Carol", "-", "k5"): "live",
    }
    sent = _stub_scope(monkeypatch, held)
    reads: list[int] = []

    async def _ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        reads.append(1)
        erased = [("user_id", f"erased-{n}") for n in range(len(reads))]
        return erased, [[] for _ in probes]

    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _ledger)
    with pytest.raises(BackendUnavailableError) as refused:
        await _page(limit=2)
    assert (refused.value.status_code, refused.value.code) == (503, "BACKEND_UNAVAILABLE")
    # Each reading names the three keys a page of two reads first, then the keys after.
    assert sent.named == [3, 4096] * 3
    assert len(reads) == 2 * 3


async def test_the_cursor_continues_after_the_last_key_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cursor's position is the last key a full page listed, sealed: a dropped key
    before it is not named, a dropped key after the last entry leaves no cursor, and
    the cursor reads back to the key it was issued after."""
    import base64

    from server.memory.app import past_time_list

    held = {_key("name-of-a-dropped-key"): "dropped", _key("o"): "live", _key("p"): "live"}
    known = datetime(2020, 1, 1, tzinfo=UTC)
    then = Instants(clock="record", record_ns=_ns(known))
    _stub_scope(monkeypatch, held, then)
    out = await past_time_list.list_at(_list_input(known_as_of=known, limit=1), then, None)
    assert [e.memory_key for e in out.entries] == ["o"] and out.truncated and out.next_cursor
    assert b"name-of-a-dropped-key" not in base64.urlsafe_b64decode(out.next_cursor)
    again = past_time_list.asked(_list_input(known_as_of=known, limit=1, cursor=out.next_cursor))
    assert again is not None and again[1] == _key("o")
    held[_key("q")] = "dropped"
    last = await past_time_list.list_at(
        _list_input(known_as_of=known, limit=1, cursor=out.next_cursor), then, again[1]
    )
    assert [e.memory_key for e in last.entries] == ["p"]
    assert (last.truncated, last.next_cursor) == (False, None)


async def test_a_page_that_ends_at_its_bound_answers_no_entry_and_a_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page that judged as many keys as it may without listing one answers no entry,
    `truncated` and a cursor whose position is the last key it judged; the page after
    it lists the key that follows. An answer with no cursor there would end the list
    before its first entry."""
    from server.memory.app import past_time_list

    most = past_time._UNLISTED_KEYS_MAX
    held = {_key(f"a{n:04d}"): "behind" for n in range(most)} | {_key("b"): "live"}
    known = datetime(2020, 1, 1, tzinfo=UTC)
    then = Instants(clock="record", record_ns=_ns(known))
    _stub_scope(monkeypatch, held, then)
    asked = _list_input(known_as_of=known, limit=5)
    first = await past_time_list.list_at(asked, then, None)
    assert (first.entries, first.truncated) == ([], True) and first.next_cursor
    assert first.coverage is not None
    assert [(g.reason, g.count) for g in first.coverage.gaps] == [("pending", most)]
    after = _list_input(known_as_of=known, limit=5, cursor=first.next_cursor)
    again = past_time_list.asked(after)
    assert again is not None and again[1] == _key(f"a{most - 1:04d}")
    last = await past_time_list.list_at(after, then, again[1])
    assert [e.memory_key for e in last.entries] == ["b"]
    assert (last.truncated, last.next_cursor) == (False, None)


async def test_a_list_at_another_time_is_priced_as_its_own_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page at another time notes the `past_time` shape, which has a budget: priced
    at the budget of today's list, every page would report a violation."""
    from server.memory.app import past_time_list
    from server.observability.budget_shape import current_budget_shape, note_budget_shape
    from server.settings.catalog import OP_BUDGETS_P99_MS, OP_SHAPE_BUDGETS_P99_MS

    _stub_page(monkeypatch, "none")
    note_budget_shape("")
    known = datetime(2020, 1, 1, tzinfo=UTC)
    await past_time_list.list_at(_list_input(known_as_of=known), INSTANTS, None)
    assert current_budget_shape() == "past_time"
    assert OP_SHAPE_BUDGETS_P99_MS["memory.list"]["past_time"] > OP_BUDGETS_P99_MS["memory.list"]


async def test_an_entry_that_serves_no_value_carries_no_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused entry is the marker a read of its key returns, which holds no
    confidence; a served one carries the version's."""
    from server.memory.app import past_time_list

    _stub_page(monkeypatch, "none")
    known = datetime(2020, 1, 1, tzinfo=UTC)
    out = await past_time_list.list_at(_list_input(known_as_of=known), INSTANTS, None)
    assert [(e.verdict, e.confidence) for e in out.entries] == [("value", 1.0)]

    async def _refused(_ch: Any, reads: Any) -> list[bool]:
        return [True for _ in reads]

    monkeypatch.setattr(past_time.refusal_store, "refused_sized", _refused)
    out = await past_time_list.list_at(_list_input(known_as_of=known), INSTANTS, None)
    assert [(e.withheld, e.value, e.confidence) for e in out.entries] == [("refused", None, 0.0)]


# ------------------------------------------------------------------ what can be answered


def _no_erasure(monkeypatch: pytest.MonkeyPatch, erasures: list[list[dict[str, str]]]) -> None:
    """The erasure ledger answers each read with the next of `erasures`, the last one
    for every read after."""
    from server.erasure.app import ledger_reads

    reads = list(erasures)

    async def _ledger(*_a: Any, **_k: Any) -> list[dict[str, str]]:
        return reads.pop(0) if len(reads) > 1 else reads[0]

    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _ledger)


def _shares_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespace has no shared copy and no history of one."""

    async def _none(
        _org: str, _ns: str, bounds: list[int], _prefix: str = ""
    ) -> list[past_time.SharedSet]:
        return [past_time.SharedSet() for _ in bounds]

    monkeypatch.setattr(past_time, "shared_at_each", _none)


async def test_coverage_fence_read_failure_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The erasure ledger is read after the bounds and the counts: when that read fails
    the request fails, and no bound or count read before it is returned."""
    from server.erasure.app import ledger_reads

    _stub(monkeypatch, "none")

    async def _down(*_a: Any, **_k: Any) -> Any:
        raise _Down("ledger")

    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _down)
    with pytest.raises(_Down, match="ledger"):
        await past_time.scope_coverage("o", "ns", INSTANTS)


@pytest.mark.parametrize("failing", ["admit", "bounds_and_heads", "earliest", "change_counts"])
async def test_coverage_store_failure_is_503(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    """The barrier and each statement failing in turn fail the request: a block built
    from the statements that succeeded would state a history start, a window or counts
    that were not read."""
    _stub(monkeypatch, failing)
    _no_erasure(monkeypatch, [[]])

    async def _counts(*_a: Any, **_k: Any) -> dict[str, int]:
        if failing == "change_counts":
            raise _Down(failing)
        return {}

    monkeypatch.setattr(past_time.store, "change_counts", _counts)
    since = Instants("record", INSTANTS.record_ns - 10)
    with pytest.raises(_Down, match=failing):
        await past_time.scope_coverage("o", "ns", INSTANTS, since=since)


async def test_coverage_projection_behind_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the Postgres authority a write answers at its commit, before ClickHouse's
    history holds its version. The read waits at the delivery barrier of its own
    namespace, then reads with sequential consistency; past the wait it answers 503
    PROJECTION_BEHIND and sends no statement. Fails when the history is read before the
    barrier, which states a start and counts without the write of a moment ago."""
    from server.core.ch import sequential_reads_active
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    _stub(monkeypatch, "none")
    _no_erasure(monkeypatch, [[]])
    delivered: list[tuple[str, list[str], int]] = []
    sent: list[bool] = []

    async def _admit(org: str, namespaces: list[str], *, owed: int, **_kw: object) -> bool:
        delivered.append((org, namespaces, owed))
        return True

    async def _oldest(*_a: Any, **_k: Any) -> int:
        sent.append(bool(delivered) and sequential_reads_active())
        return INSTANTS.record_ns - 5

    monkeypatch.setattr(pg_validation, "admit", _admit)
    monkeypatch.setattr(past_time.store, "oldest_version", _oldest)
    read = await past_time.scope_coverage("o", "ns", INSTANTS)
    assert read.at.kinds[0].retained_from == bound_time(INSTANTS.record_ns - 5)
    assert delivered == [("o", ["ns"], pg_memory.MEMORY_ROW)] and sent == [True]

    async def _behind(org: str, namespaces: list[str], *, owed: int, **_kw: object) -> bool:
        raise ProjectionBehindError("the history is behind")

    monkeypatch.setattr(pg_validation, "admit", _behind)
    with pytest.raises(ProjectionBehindError) as refused:
        await past_time.scope_coverage("o", "ns", INSTANTS)
    assert (refused.value.status_code, refused.value.code) == (503, "PROJECTION_BEHIND")
    assert sent == [True]


async def test_coverage_reads_the_oldest_version_whatever_the_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where the history starts is this read's answer, so it runs the aggregate with
    `past_time_retained_from` off, where a read of content does not; it names every
    kind, and counts no basis on a world question. Fails when the block has no
    `retained_from` by default, or lists a kind at `none` as a gap."""
    from server.core.past_time import KIND_LEVELS, bound_time

    _stub(monkeypatch, "none")
    _no_erasure(monkeypatch, [[]])
    oldest = INSTANTS.record_ns + 5

    async def _oldest(*_a: Any, **_k: Any) -> int:
        return oldest

    monkeypatch.setattr(past_time.store, "oldest_version", _oldest)
    assert past_time.settings.past_time_retained_from is False
    world = Instants("both", INSTANTS.record_ns, NOW - timedelta(days=3))
    read = await past_time.scope_coverage("o", "ns", world)
    block = read.at
    assert (read.start, read.changes, block.valid_basis) == (None, None, None)
    assert [(k.kind, k.level, k.reason) for k in block.kinds] == [
        (kind, level, reason) for kind, (level, reason) in KIND_LEVELS.items()
    ]
    assert block.kinds[0].retained_from == bound_time(oldest)
    assert [(g.kind, g.reason) for g in block.gaps] == [("memory", "before_retained_history")]
    assert f"which starts {bound_time(oldest):%Y-%m-%d}" in block.summary
    assert block.todays == ["access"] and not block.complete


@pytest.mark.parametrize(
    ("oldest_offset", "window_days", "settled"),
    [(-5, 0, True), (5, 30, False)],
)
async def test_coverage_is_the_block_of_a_content_read_at_the_same_scope_and_time(
    monkeypatch: pytest.MonkeyPatch, oldest_offset: int, window_days: int, settled: bool
) -> None:
    """A read by key, a list page, a change list and the statement of what can be
    answered, at one scope and time, carry one coverage block: the same clock, instants,
    namespace, memory entry, gaps, precision and window. Fails when the statement
    gathers a bound, a window or a gap another way than the reads of content do. The
    change list judges the start of its history against `since`, as the statement's
    block for the start of the period does."""
    from server.memory.api.models_temporal import MemoryChangesInput
    from server.memory.app import changes
    from server.memory.store.past_time import ChangedPage

    _stub(monkeypatch, "none")
    _no_erasure(monkeypatch, [[]])
    at = replace(INSTANTS, settled=settled)
    oldest = at.record_ns + oldest_offset

    async def _oldest(*_a: Any, **_k: Any) -> int:
        return oldest

    async def _none(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def _no_page(*_a: Any, **_k: Any) -> ChangedPage:
        return ChangedPage([], False)

    async def _no_counts(*_a: Any, **_k: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(past_time.store, "oldest_version", _oldest)
    monkeypatch.setattr(past_time.store, "keys_at", _none)
    monkeypatch.setattr(past_time.store, "changed_keys", _no_page)
    monkeypatch.setattr(past_time.store, "change_counts", _no_counts)
    monkeypatch.setattr(past_time.settings, "past_time_retained_from", True)
    monkeypatch.setattr(past_time.settings, "retention_memory_days", window_days)

    def tied(block: Any) -> dict[str, Any]:
        whole = block.model_dump()
        return {
            name: whole[name]
            for name in (
                "clock",
                "known_as_of",
                "record_defaulted",
                "as_of",
                "namespace",
                "complete",
                "gaps",
                "todays",
                "precision",
                "retention_days",
            )
        } | {"memory": whole["kinds"][0]}

    stated = await past_time.scope_coverage("o", "ns", at)
    by_key = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], at)
    page = await _page()
    assert page.listed == ()
    expected = ["before_retained_history", "retention_window", "pending"] if window_days else []
    assert [g.reason for g in stated.at.gaps] == expected
    assert tied(by_key.coverage) == tied(stated.at)
    # The page read the record time of `at`; its block states whether that is settled.
    assert tied(page.coverage(at, "ns")) == tied(stated.at)

    since = bound_time(at.record_ns) - timedelta(hours=1)
    until = bound_time(at.record_ns)
    monkeypatch.setattr(changes, "utc_now", lambda: NOW if settled else until)
    monkeypatch.setattr(past_time, "utc_now", lambda: NOW if settled else until)
    listed = await changes.handle_memory_changes(
        MemoryChangesInput(org="o", namespace="ns", since=since, until=until)
    )
    _, end = changes.period_bounds(since, until, NOW if settled else until)
    start = Instants("record", record_bound_ns(since))
    period = await past_time.scope_coverage("o", "ns", end, since=start)
    assert period.start is not None and period.changes == dict.fromkeys(
        ("added", "revised", "retired", "deleted", "restored"), 0
    )
    assert period.changes == listed.counts
    # The change list's one block: the end's, with the start's judgement of the history.
    ends = tied(period.at)
    ends["gaps"] = [g for g in tied(period.start)["gaps"] if g["reason"] == _BEFORE] + [
        g for g in ends["gaps"] if g["reason"] != _BEFORE
    ]
    ends["complete"] = not ends["gaps"]
    assert tied(listed.coverage) == ends


async def test_coverage_under_an_erasure_is_that_of_the_namespace_without_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ledger names a user after the first statements: they run again without that
    user's rows, and the block and the counts are those of the second run. A fence over
    the namespace answers as a namespace that holds no history. No field of either
    answer names an erasure. Fails when the first run's bound or counts are returned."""
    from server.memory.store.past_time import ChangeQuery

    _stub(monkeypatch, "none")
    user = [{"scope_type": "user_id", "scope_value": "Carol"}]
    _no_erasure(monkeypatch, [user])
    asked: list[tuple[str, ...]] = []

    async def _oldest(*_a: Any, fenced_users: Any = (), **_k: Any) -> int:
        asked.append(tuple(fenced_users))
        return INSTANTS.record_ns - (50 if fenced_users else 900)

    async def _counts(query: ChangeQuery, **_k: Any) -> dict[str, int]:
        return {"added": 1} if query.fenced_users else {"added": 4, "deleted": 2}

    monkeypatch.setattr(past_time.store, "oldest_version", _oldest)
    monkeypatch.setattr(past_time.store, "change_counts", _counts)
    since = Instants("record", INSTANTS.record_ns - 500)
    read = await past_time.scope_coverage("o", "ns", INSTANTS, since=since)
    assert asked == [(), ("carol",)]
    assert read.at.kinds[0].retained_from == bound_time(INSTANTS.record_ns - 50)
    assert read.start is not None
    assert [g.reason for g in read.start.gaps] == [_BEFORE]
    assert read.changes == {"added": 1, "revised": 0, "retired": 0, "deleted": 0, "restored": 0}

    _no_erasure(monkeypatch, [[{"scope_type": "namespace", "scope_value": "ns"}]])
    erased = await past_time.scope_coverage("o", "ns", INSTANTS, since=since)
    empty = dict.fromkeys(read.changes, 0)
    assert (erased.at.kinds[0].retained_from, erased.at.gaps, erased.changes) == (None, [], empty)
    assert erased.start is not None and erased.start.gaps == []
    for answer in (read, erased):
        blocks = [answer.at.model_dump_json(), answer.start.model_dump_json()]  # type: ignore[union-attr]
        assert not any("eras" in block.lower() or "carol" in block.lower() for block in blocks)


async def test_coverage_under_a_speaker_erasure_counts_without_the_extractors_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ledger names a speaker erasure whose reach covers the namespace after the first
    statements: the counts are read again without the extractor's keys, and the answer is
    the second reading's. Fails when the counts statement does not carry the fence, which
    counts the keys a read of the extractor's history would not serve."""
    from server.memory.store.past_time import ChangeQuery

    _stub(monkeypatch, "none")
    speaker = '{"v":"speaker:fence","namespaces":["ns"],"decisions_reach":"scope","mirrors":{}}'
    _no_erasure(monkeypatch, [[{"scope_type": "speaker", "scope_value": speaker}]])
    asked: list[tuple[bool, tuple[str, ...]]] = []

    async def _counts(query: ChangeQuery, **_k: Any) -> dict[str, int]:
        asked.append((query.fenced_extractor, query.fenced_users))
        return {"added": 1} if query.fenced_extractor else {"added": 3}

    monkeypatch.setattr(past_time.store, "change_counts", _counts)
    since = Instants("record", INSTANTS.record_ns - 500)
    read = await past_time.scope_coverage("o", "ns", INSTANTS, since=since)
    assert asked == [(False, ()), (True, ())]
    assert read.changes is not None and read.changes["added"] == 1


async def test_coverage_whose_every_reading_meets_a_new_erasure_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each reading of the ledger names a user the reading before lacked: the request
    ends with a 503 after a bounded number of readings, and no bound is returned."""
    from server.core.errors import BackendUnavailableError

    _stub(monkeypatch, "none")
    _no_erasure(
        monkeypatch,
        [[{"scope_type": "user_id", "scope_value": f"u{n}"}] for n in range(8)],
    )
    with pytest.raises(BackendUnavailableError):
        await past_time.scope_coverage("o", "ns", INSTANTS)


def _coverage_input(**fields: Any) -> Any:
    from server.identity.api.models import NamespaceHistoryCoverageInput

    return NamespaceHistoryCoverageInput(**{"org": "o", "namespace": "ns", **fields})


@pytest.mark.parametrize(
    "fields",
    [
        {"until": NOW - timedelta(days=1)},
        {"since": NOW - timedelta(days=2), "known_as_of": NOW - timedelta(days=1)},
        {"since": NOW - timedelta(days=2), "as_of": NOW - timedelta(days=1)},
        {"since": NOW - timedelta(days=1), "until": NOW - timedelta(days=2)},
        {"since": NOW - timedelta(days=1), "until": NOW - timedelta(days=1)},
    ],
)
async def test_coverage_takes_one_instant_or_one_period(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    """`until` alone, a period beside an instant, and a period that ends at or before
    its start are refused before any statement: fails when one of them is answered."""
    from server.core.errors import ValidationError
    from server.identity.app import namespace_history_coverage as op

    _stub(monkeypatch, "admit")
    monkeypatch.setattr(op, "utc_now", lambda: NOW)
    with pytest.raises(ValidationError):
        await op.handle_namespace_history_coverage(_coverage_input(**fields))


async def test_coverage_with_no_time_field_is_the_instant_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No time field reads now, settled, with `record_defaulted`; a period with no
    `until` ends now; a record time in the future is refused."""
    from server.core.errors import KnownAsOfInFutureError
    from server.identity.app import namespace_history_coverage as op

    _stub(monkeypatch, "none")
    _no_erasure(monkeypatch, [[]])
    _shares_nothing(monkeypatch)

    async def _no_counts(*_a: Any, **_k: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(past_time.store, "change_counts", _no_counts)
    monkeypatch.setattr(op, "utc_now", lambda: NOW)
    now = await op.handle_namespace_history_coverage(_coverage_input())
    block = now.coverage
    assert (block.clock, block.known_as_of, block.record_defaulted) == ("record", NOW, True)
    assert block.precision.settled and block.complete
    assert (now.coverage_start, now.changes) == (None, None)

    since = NOW - timedelta(days=2)
    period = await op.handle_namespace_history_coverage(_coverage_input(since=since))
    assert period.coverage.known_as_of == NOW and period.coverage.record_defaulted
    assert period.coverage_start is not None and period.coverage_start.known_as_of == since
    assert period.changes is not None and set(period.changes) == {
        "added",
        "revised",
        "retired",
        "deleted",
        "restored",
    }
    for fields in ({"known_as_of": NOW + timedelta(hours=1)}, {"since": NOW + timedelta(hours=1)}):
        with pytest.raises(KnownAsOfInFutureError):
            await op.handle_namespace_history_coverage(_coverage_input(**fields))


async def test_coverage_reads_the_history_starts_and_the_shared_copies_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read of where the skill and guide history starts and the read of the shared
    copies each wait, inside the read, until the other has started. Fails by the
    timeout when the op runs one after the other: the first then waits for a read the
    op has not sent."""
    import asyncio

    from server.identity.app import namespace_history_coverage as op

    _stub(monkeypatch, "none")
    _no_erasure(monkeypatch, [[]])
    started = {"starts": asyncio.Event(), "shared": asyncio.Event()}

    async def _starts(*_a: Any) -> dict[str, datetime]:
        started["starts"].set()
        await started["shared"].wait()
        return {}

    async def _shared(_org: str, _ns: str, asked: list[Any]) -> list[past_time.SharedSet]:
        started["shared"].set()
        await started["starts"].wait()
        return [past_time.SharedSet() for _ in asked]

    monkeypatch.setattr(op, "_history_starts", _starts)
    monkeypatch.setattr(op, "_shared", _shared)
    monkeypatch.setattr(op, "utc_now", lambda: NOW)
    async with asyncio.timeout(1):
        out = await op.handle_namespace_history_coverage(_coverage_input())
    assert out.coverage.complete


async def test_coverage_of_a_period_is_priced_as_its_own_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A period notes the `period` shape, held to the budget of `memory.changes`, whose
    counts pass it runs over the whole window; an instant notes no shape and keeps the
    op's own budget. Priced at the instant's budget, a period inside the change list's
    would report a violation."""
    from server.identity.app import namespace_history_coverage as op
    from server.observability.budget_shape import current_budget_shape, note_budget_shape
    from server.settings.catalog import OP_BUDGETS_P99_MS, OP_SHAPE_BUDGETS_P99_MS

    _stub(monkeypatch, "none")
    _no_erasure(monkeypatch, [[]])
    _shares_nothing(monkeypatch)

    async def _no_counts(*_a: Any, **_k: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(past_time.store, "change_counts", _no_counts)
    monkeypatch.setattr(op, "utc_now", lambda: NOW)
    note_budget_shape("")
    await op.handle_namespace_history_coverage(_coverage_input(known_as_of=NOW - timedelta(days=1)))
    assert current_budget_shape() == ""
    await op.handle_namespace_history_coverage(_coverage_input(since=NOW - timedelta(days=2)))
    assert current_budget_shape() == "period"
    shapes = OP_SHAPE_BUDGETS_P99_MS["namespace.history_coverage"]
    assert shapes == {"period": OP_BUDGETS_P99_MS["memory.changes"]}
    assert shapes["period"] > OP_BUDGETS_P99_MS["namespace.history_coverage"]


async def test_coverage_over_a_ceiling_says_what_a_caller_can_narrow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read that dates the history covers the namespace's whole version range
    whatever the request's times. Over a ceiling of one request it is refused, and the
    refusal says that a shorter window narrows a period only: fails when it tells a
    caller of an instant to send a shorter window."""
    from server.core import ch as ch_core
    from server.core.errors import ValidationError

    _stub(monkeypatch, "none")
    _no_erasure(monkeypatch, [[]])
    over = RuntimeError(
        "Code: 158. DB::Exception: Limit for rows (controlled by 'max_rows_to_read' setting)"
        " exceeded, max rows: 1.00 thousand, current rows: 8.19 thousand. (TOO_MANY_ROWS)"
    )

    async def _capped(*_a: Any, **_k: Any) -> int:
        ch_core._raise_if_caller_cap(over)
        raise over

    monkeypatch.setattr(past_time.store, "oldest_version", _capped)
    with pytest.raises(ValidationError) as refused:
        await past_time.scope_coverage("o", "ns", INSTANTS)
    hint = str(refused.value)
    assert "narrow it (a shorter window for a period;" in hint
    assert hint.endswith("whole version range and cannot be narrowed)")


def test_coverage_mcp_text_starts_with_the_sentence_of_the_instant() -> None:
    """The answer holds two blocks; the text of a tool result starts with the sentence
    of `coverage`, the instant asked or the period's end, never the start's."""
    from server.identity.api.models import NamespaceHistoryCoverageOutput
    from server.transport.lean_results import coverage_field

    assert coverage_field(NamespaceHistoryCoverageOutput) == "coverage"


# ------------------------------------------------------------------ a search's candidates


async def _ranked() -> past_time.RankedRead:
    """The guards of a search at another time over one candidate, matched on the hash
    of the version the history holds."""
    served = ("active", "conflicted")
    return await past_time.read_ranked(
        "o",
        "ns",
        INSTANTS,
        [(KEY, "abc")],
        limit=5,
        stated_dates_only=False,
        rule=past_time.ReadRule(served, served, expiry_applies=True, ends_apply=True),
        matches=lambda _row: True,
    )


async def test_search_guards_serve_the_candidate_when_every_statement_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(monkeypatch, "none", served=True)
    read = await _ranked()
    assert list(read.served) == [KEY] and read.left_out == ()
    answer = read.served[KEY]
    assert answer.refused is False and answer.row is not None and answer.row.value == "v"


async def test_search_fence_read_failure_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """A search whose erasure ledger cannot be read serves no candidate: the request
    fails, where an answer without the fence could return erased content."""
    _stub(monkeypatch, "ledger", served=True)
    with pytest.raises(_Down, match="ledger"):
        await _ranked()


@pytest.mark.parametrize("failing", ["bounds_and_heads", "versions_at", "version_rows", "refusals"])
async def test_search_store_failure_is_503_no_partial(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Each statement of the guards fails the request when it fails: no hit is built
    from the ones that succeeded."""
    _stub(monkeypatch, failing, served=True)
    with pytest.raises(_Down, match=failing):
        await _ranked()


async def test_a_candidate_matched_on_another_text_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leg matched a text the key did not hold at the time asked (a vector of a later
    text): the candidate is left out, never served with the text of then."""
    _stub(monkeypatch, "none", served=True)
    served = ("active", "conflicted")
    read = await past_time.read_ranked(
        "o",
        "ns",
        INSTANTS,
        [(KEY, "a-later-text")],
        limit=5,
        stated_dates_only=False,
        rule=past_time.ReadRule(served, served, expiry_applies=True, ends_apply=True),
        matches=lambda _row: True,
    )
    assert read.served == {}


async def test_named_versions_are_read_whole_in_the_one_read_of_their_keys() -> None:
    """A read of named versions sends one statement, which reads each version asked at
    itself: the rows of each version's page by the sort key, each name's `LIMIT` taken
    for each version apart, then those rows whole, joined to the versions asked by a hash
    of their key. A version asked whole keeps its text in its own list and every other
    row has none. Fails when the text is read by a second statement, when a version that
    is not asked whole keeps its text, when the versions are read at one bound, when each
    row is matched to the versions asked by a pass over all of them, or when a slice of a
    long list parts a key from the versions asked of it: the key's lists would then come
    back twice."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store
    from server.memory.store.sql import SERVED_VALUE
    from tests.unit.ch_fake import RecordingCH

    other = ("a", "-", "-", "k2")
    ch = RecordingCH(strict=False)
    asked = [(KEY, 7), (other, 3), (KEY, 5)]
    await store.versions_naming(
        "o", "ns", asked, whole={(KEY, 7), (other, 3)}, scope=WHOLE_NAMESPACE, ch=ch
    )
    [call] = ch.calls
    sql = " ".join(call.sql.split())
    named = "IN {named:Array(Tuple(String, String, String, String, UInt64))}"
    only = f"if((agent, user_id, session_id, memory_key, version) {named}, "
    assert f"{only}{SERVED_VALUE}, '') AS value," in sql
    assert f"{only}memory_versions.value, '') AS value_text" in sql
    assert f"{only}toString(value_json), '') AS value_json" in sql
    assert sql.count(named) == 3
    assert (
        "SELECT * REPLACE (if(bound = version, value, '') AS value, if(bound = version,"
        " value_text, '') AS value_text, if(bound = version, value_json, '') AS value_json)"
    ) in sql
    keys = "agent, user_id, session_id, memory_key"
    joined = (
        "INNER JOIN (SELECT t.1 AS agent, t.2 AS user_id, t.3 AS session_id, t.4 AS"
        " memory_key, t.5 AS bound FROM (SELECT arrayJoin({asked:Array(Tuple(String, String,"
        f" String, String, UInt64))}}) AS t)) AS asked USING ({keys})"
    )
    assert sql.count(joined) == 2 and "arrayFilter" not in sql
    assert (
        f"AND (namespace, {keys}, version) IN ( SELECT namespace, {keys}, version FROM"
        f" (SELECT namespace, {keys}, version FROM loom.memory_versions FINAL PREWHERE"
    ) in sql
    assert sql.count("version <= {k:UInt64}") == 2
    assert sql.count("WHERE version <= bound ORDER BY version DESC") == 2
    assert sql.count("ORDER BY version DESC") == 2
    assert sql.count(f"LIMIT {{per_key:UInt32}} BY bound, namespace, {keys}") == 2
    assert call.params["ids"] == [KEY, other]
    assert call.params["asked"] == [(*KEY, 7), (*KEY, 5), (*other, 3)]
    assert call.params["named"] == [(*KEY, 7), (*other, 3)]
    assert (call.params["k"], call.params["per_key"]) == (7, store.VERSIONS_PER_KEY)

    # More keys than one bound list carries: every slice asks its own keys' versions.
    long = [(("a", "-", "-", f"key-{i}-" + "x" * 500), v) for i in range(300) for v in (1, 2)]
    ch = RecordingCH(strict=False)
    await store.versions_naming("o", "ns", long, whole=set(long), scope=WHOLE_NAMESPACE, ch=ch)
    assert len(ch.calls) > 1
    for call in ch.calls:
        assert [n[:4] for n in call.params["asked"][::2]] == call.params["ids"]
        assert call.params["named"] == call.params["asked"]
    assert [key for call in ch.calls for key in call.params["ids"]] == [k for k, _ in long[::2]]


async def test_a_cut_ladder_names_the_lowest_version_it_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ladder lists the newest `LADDER_VERSIONS` versions of a key under each identity
    and each name, the namespace and its shadow apart. Fails when a list that holds more
    is not reported with the lowest version it names, below which a version may be held
    and not listed, when a list that is whole is reported as cut, or when another name's
    versions count toward a name's list."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store

    class _Rows:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self.rows = rows

        async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
            return self.rows

    def version(agent: str, key: str, stamp: int, namespace: str = "ns") -> dict[str, Any]:
        return {
            "namespace": namespace,
            "agent": agent,
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "version": stamp,
            "sha256": "",
            "readable": 1,
            "deleted": 0,
            "status": "active",
            "counts_from": stamp,
        }

    monkeypatch.setattr(store, "LADDER_VERSIONS", 2)
    # Newest first by key, as the statement returns them: one version under the shadow,
    # three under one writer in the namespace, two under another, and a second key with
    # one.
    rows = [
        version("a", "k", 10, "ns~derived"),
        version("a", "k", 9),
        version("a", "k", 8),
        version("b", "k", 7),
        version("a", "k", 6),
        version("b", "k", 5),
        version("a", "other", 4),
    ]
    held, cut = await store.ladder("o", "ns", ["k", "other"], scope=WHOLE_NAMESPACE, ch=_Rows(rows))
    assert [(v.key_id[0], v.namespace, v.version) for v in held["k"]] == [
        ("a", "ns~derived", 10),
        ("a", "ns", 9),
        ("a", "ns", 8),
        ("b", "ns", 7),
        ("b", "ns", 5),
    ]
    assert [v.version for v in held["other"]] == [4]
    assert cut == {"k": 8}

    copies = [
        {"memory_key": "k", "version": 9, "retired": 0},
        {"memory_key": "k", "version": 8, "retired": 0},
        {"memory_key": "k", "version": 7, "retired": 0},
        {"memory_key": "other", "version": 3, "retired": 1},
    ]
    shared, cut = await store.shared_ladder("o", "ns", ["k", "other"], ch=_Rows(copies))
    assert shared == {"k": [(9, False), (8, False)], "other": [(3, True)]}
    assert cut == {"k": 8}


async def test_todays_rows_under_the_postgres_authority_keep_the_callers_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority today's rows are the authority's heads. Fails when
    a head of another user is returned to a caller whose scope is their own rows, when
    a row is filed under another key than its `(agent, user_id, session_id,
    memory_key)`, or when a ClickHouse statement is sent."""
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.store import past_time as store
    from tests.unit.ch_fake import RecordingCH

    mine, theirs = ("a", "u-1", "-", "k"), ("a", "u-2", "-", "k")

    def head(key: tuple[str, str, str, str], text: str) -> dict[str, Any]:
        agent, user_id, session_id, memory_key = key
        return {
            "memory_id": f"00000000-0000-4000-8000-00000000000{user_id[-1]}",
            "org": "o",
            "namespace": "ns",
            "agent": agent,
            "user_id": user_id,
            "session_id": session_id,
            "memory_key": memory_key,
            "memory_type": "semantic",
            "value": text,
            "confidence": 1.0,
            "version": 7,
            "pinned": False,
            "created_at": datetime(2030, 1, 1, tzinfo=UTC),
        }

    asked: list[list[Any]] = []

    async def heads_by_keys(keys: Any, **_: Any) -> dict[Any, dict[str, Any]]:
        asked.append(list(keys))
        return {
            ("o", "ns", *mine): head(mine, "my text"),
            ("o", "ns", *theirs): head(theirs, "their text"),
        }

    monkeypatch.setattr(store.pg, "enabled", lambda: True)
    monkeypatch.setattr(store.pg_memory, "heads_by_keys", heads_by_keys)
    # Strict: a statement sent to ClickHouse fails the test.
    ch = RecordingCH()
    own_user = ReadFilters(scope="own_user", user_id="u-1", session_id=None)
    rows = await store.rows_today("o", "ns", [mine, theirs], scope=own_user, ch=ch)

    assert list(rows) == [mine] and list(rows[mine]) == ["ns"]
    row = rows[mine]["ns"]
    assert (row.agent, row.user_id, row.session_id, row.memory_key) == mine
    assert row.value == "my text"
    assert asked == [[("o", "ns", *mine), ("o", "ns", *theirs)]]
    assert ch.calls == []


async def test_todays_rows_under_the_postgres_authority_read_each_readable_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority today's rows are the heads of the namespace and of each
    shadow the request may read, each filed under the name it is held under: a key whose
    live row is in the shadow alone has that row, a key with a row under both names has
    both, and a key whose shadow row is of a set the request does not read has none. A
    version an open publication request lets the reader read is no row of today, as on
    ClickHouse: a key with it in the shadow beside the reader's row in the namespace has
    the namespace's row alone. Fails when the shadow's heads are not asked for, when a row
    is filed under another name than its own, when a row the scope does not admit is
    returned, when the requested version is, or when a ClickHouse statement is sent."""
    from server.core import label_scope, naming, pg
    from server.core.label_scope import RequestedRow
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store
    from server.memory.store import pg_memory
    from tests.unit.ch_fake import RecordingCH

    shadow = naming.shadow_of("ns")
    keys = ("there", "both", "hidden", "requested")
    there, both, hidden, requested = (("a", "-", "-", k) for k in keys)
    kept = RequestedRow("00000000-0000-4000-8000-00000000000b", 9, "e" * 64, "ns")

    def head(
        name: str, key: tuple[str, ...], label_set: int, memory_id: str = "", sha: str = ""
    ) -> dict[str, Any]:
        agent, user_id, session_id, memory_key = key
        return {
            "memory_id": memory_id or "00000000-0000-4000-8000-000000000001",
            "content_sha256": sha or "c" * 64,
            "org": "o",
            "namespace": name,
            "agent": agent,
            "user_id": user_id,
            "session_id": session_id,
            "memory_key": memory_key,
            "memory_type": "semantic",
            "value": f"{memory_key} in {name}",
            "confidence": 1.0,
            "version": 7,
            "pinned": False,
            "label_set_id": label_set,
            "created_at": datetime(2030, 1, 1, tzinfo=UTC),
        }

    held = {
        ("o", shadow, *there): head(shadow, there, 7),
        ("o", "ns", *both): head("ns", both, 0),
        ("o", shadow, *both): head(shadow, both, 7),
        ("o", shadow, *hidden): head(shadow, hidden, 9),
        ("o", "ns", *requested): head("ns", requested, 0),
        ("o", shadow, *requested): head(shadow, requested, 9, kept.memory_id, kept.content_sha256),
    }
    asked: list[list[Any]] = []

    async def heads_by_keys(keys: Any, **_: Any) -> dict[Any, dict[str, Any]]:
        asked.append(list(keys))
        return {k: held[k] for k in keys if k in held}

    async def load(org: str, targets: Any) -> LabelScope:
        return LabelScope(
            targets=("ns",), org="o", shadows={shadow: (7,)}, requested={shadow: (kept,)}
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    # Strict: a statement sent to ClickHouse fails the test.
    ch: Any = RecordingCH()
    ids = [there, both, hidden, requested]
    rows = await store.rows_today("o", "ns", ids, scope=WHOLE_NAMESPACE, ch=ch)

    assert {key: {name: row.value for name, row in by.items()} for key, by in rows.items()} == {
        there: {shadow: f"there in {shadow}"},
        both: {"ns": "both in ns", shadow: f"both in {shadow}"},
        requested: {"ns": "requested in ns"},
    }
    assert asked == [[("o", name, *i) for name in ("ns", shadow) for i in ids]]
    assert ch.calls == []


async def test_refused_texts_matches_every_value_in_one_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each value is its own probe and every probe is matched at once: on ClickHouse one
    read of the scope's sizes and one digest match, as many statements when every value
    is refused as when one is; under the Postgres authority one batch on one connection.
    `refused_texts` answers the positions that matched."""
    from server.core.hashing import sha256_value
    from server.memory.store import refusals as refusal_store

    values = [f"text {n}" for n in range(8)]

    class _CH:
        def __init__(self, refused: set[str]) -> None:
            self.refused = {sha256_value(v) for v in refused}
            self.sent: list[str] = []

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            self.sent.append(sql)
            if "candidates" not in params:
                # The sizes of the user's scope: it holds the hash of a whole value.
                return [{"units": 0, "held_kind": "identity", "holder": "u", "held": "value"}]
            return [
                {"held_kind": "identity", "holder": "u", "held": "value", "size": 0, "hash": h}
                for kind, size, h in params["candidates"]
                if h in self.refused
            ]

    monkeypatch.setattr(refusal_store.pg, "enabled", lambda: False)
    for refused in ({values[5]}, set(values), set()):
        ch = _CH(refused)
        matched = await refusal_store.refused_each(ch, ("o", "ns", "u"), values, erasure_only=False)
        assert matched == [v in refused for v in values]
        assert len(ch.sent) == 2, refused
    assert (
        await refusal_store.refused_each(_CH(set()), ("o", "ns", "u"), [], erasure_only=False) == []
    )

    batches: list[int] = []

    async def _many(probes: list[Any]) -> list[bool]:
        batches.append(len(probes))
        return [True] * len(probes)

    monkeypatch.setattr(refusal_store.pg, "enabled", lambda: True)
    monkeypatch.setattr(refusal_store, "refused_values_many", _many)
    assert await refusal_store.refused_each(None, ("o", "ns", "u"), values, erasure_only=True) == [
        True
    ] * len(values)
    assert batches == [len(values)]

    async def _each(_ch: Any, key: Any, probed: list[Any], *, erasure_only: bool) -> list[bool]:
        assert key == ("o", "ns", "u") and erasure_only
        return [v == values[5] for v in probed]

    monkeypatch.setattr(past_time, "get_client", lambda: None)
    monkeypatch.setattr(past_time.refusal_store, "refused_each", _each)
    assert await past_time.refused_texts("o", "ns", "u", values, erasure_only=True) == {5}
    assert await past_time.refused_texts("o", "ns", "u", [], erasure_only=True) == set()
