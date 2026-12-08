"""The read of memory at another time: the head check, the retention window, the item
fields, and that a store that fails fails the request with no partial answer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.past_time import Instants
from server.memory.app import past_time
from server.memory.store.history import HistoryVersion
from server.memory.store.past_time import Head, KeyBounds, Registration
from server.memory.store.rows import MemoryRow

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


# ------------------------------------------------------------------ what memory.history lists


def _listed(version: int, **cols: Any) -> HistoryVersion:
    """One version of KEY as `memory.history` reads it."""
    base: dict[str, Any] = {
        "memory_id": "00000000-0000-0000-0000-00000000000a",
        "version": version,
        "value": f"text of {version}",
        "agent": "a",
        "created_at": (NOW - timedelta(days=1)).replace(tzinfo=None),
    }
    return HistoryVersion.from_row({**base, **cols})


def _as_read(listed: HistoryVersion) -> MemoryRow:
    """The same version as a read by exact version reads it."""
    return _row(listed.version, created_at=listed.created_at, expires_at=listed.expires_at)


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
    probed: list[Any] = []
    registration = Registration(retention_days, NOW - timedelta(days=400))

    async def _bounds_heads(*_a: Any, **_k: Any) -> Any:
        return ({KEY: bounds} if bounds else {}, {KEY: head} if head else {}, registration)

    async def _no_fence(*_a: Any, **_k: Any) -> past_time.Fence:
        return past_time.Fence()

    async def _probe(_ch: Any, _scope: Any, values: list[Any], *, erasure_only: bool) -> bool:
        probed.extend(values)
        return False

    monkeypatch.setattr(past_time, "utc_now", lambda: NOW)
    monkeypatch.setattr(past_time.pg, "enabled", lambda: False)
    monkeypatch.setattr(past_time.settings, "retention_memory_days", 0)
    monkeypatch.setattr(past_time.store, "bounds_and_heads", _bounds_heads)
    monkeypatch.setattr(past_time, "_fence", _no_fence)
    monkeypatch.setattr(past_time, "get_client", lambda: None)
    monkeypatch.setattr(past_time.refusal_store, "refused_values", _probe)
    return await past_time.history_guard("o", "ns", "k", rows, 0), probed


async def test_the_history_of_a_high_key_past_its_expiry_lists_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read of any version of a `high` key whose head is past its expiry answers as a
    key that never existed, under no retention window too. `memory.history` lists no
    version of it and probes none of its texts."""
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
    # A key with another label is listed, and so is a `high` key whose expiry is ahead.
    plain, probed = await _guard(monkeypatch, listed, _bounds(version), head)
    assert not plain.hides(listed[0]) and probed == [f"text of {version}"]
    ahead = _head(version, expires_at=NOW + timedelta(hours=1))
    kept, _ = await _guard(monkeypatch, listed, _bounds(version, high=True), ahead)
    assert not kept.hides(listed[0])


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


async def test_the_history_lists_no_version_of_an_earlier_life_the_window_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key deleted and written again holds an earlier life. Once the retention window
    has removed that life, a read of one of its versions serves nothing, and
    `memory.history` lists the versions of the later life alone and probes only their
    texts. With no window every version is listed."""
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
    unbounded, probed = await _guard(monkeypatch, listed, bounds, head)
    assert [unbounded.hides(r) for r in listed] == [False, False, False]
    assert probed == [f"text of {again}", f"text of {first}"]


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

    async def _audit(_org: str, _ns: str, _agent: str, served: Any) -> None:
        audited.extend(served)

    monkeypatch.setattr(past_time, "read_keys", _ok(past_time.PastRead({"k": answer}, coverage)))
    monkeypatch.setattr(past_time, "audit_high_reads", _audit)
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_a, **_k: None)
    monkeypatch.setattr(id_namespace, "namespace_for_id", _ok("ns"))
    monkeypatch.setattr(past_time.store, "key_of_id", _ok(KEY))
    identity = {"org": "o", "namespace": "ns", "agent": "a"}
    notes: Notes = {}
    token = read_receipts._notes.set(notes)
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

    async def _admit(org: str, namespaces: list[str], *, owed: int) -> bool:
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

    monkeypatch.setattr(pg_validation, "admit", _admit)
    monkeypatch.setattr(memory_repo, "get_by_id", _head_in_scope)
    monkeypatch.setattr(past_time.store, "key_of_id", _key_of_id)
    monkeypatch.setattr(id_namespace, "namespace_for_id", _namespace)
    monkeypatch.setattr(past_time, "read_keys", _read)
    asked = MemoryGetByIdInput(org="o", memory_id=_MEMORY_ID, as_of=_ASKED)
    token = read_receipts._notes.set({})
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
    held = _judge(_bounds(version), _head(version), rows=[_row(version, value="the vault code")])
    deleted = _judge(
        _bounds(version + 5, last_delete=version + 5),
        _head(version + 5, tombstoned_at=NOW),
        rows=[_row(version, value="kept in history")],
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
    shape = {"found": True, "unchanged": False, "verdict": "value"}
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
            "bounds_and_heads": ({KEY: _bounds(version)}, {KEY: _head(version)}, None),
        }
    stubs: dict[str, tuple[Any, str, Any]] = {
        "admit": (pg_validation, "admit", False),
        "versions_at": (past_time.store, "versions_at", held["versions_at"]),
        "bounds_and_heads": (past_time.store, "bounds_and_heads", held["bounds_and_heads"]),
        "holders_at": (past_time.store, "holders_at", {}),
        "history_start": (past_time.store, "before_retained_history", False),
        "earliest": (past_time.history_store, "earliest_version_in_namespace", 0),
        "refusals": (past_time.refusal_store, "refused_sized", False),
        "whole_probe": (past_time.refusal_store, "refused_values", False),
    }
    for name, (owner, attr, value) in stubs.items():
        monkeypatch.setattr(owner, attr, _fail if name == failing else _ok(value))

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

    monkeypatch.setattr(past_time.history_store, "earliest_version_in_namespace", _oldest)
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
        return {wider: _bounds(version)}, {wider: _head(version)}, None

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


async def test_bounds_and_heads_are_one_statement() -> None:
    """One statement answers the three: a row of the history's leg is a key's bounds, a
    row of the head's leg its head, and the row of the directory's leg the namespace's
    registration. A key with a head and no history has a head only."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import past_time as store

    created = NOW - timedelta(days=1)
    lagging = ("a", "-", "-", "lagging")
    key_cols = dict(zip(("agent", "user_id", "session_id", "memory_key"), KEY, strict=True))
    blank = {"last_delete": 0, "next_above": 0, "high": 0, "anonymized_through": 0}
    rows = [
        {**key_cols, "head": 0, "newest": 7, **blank, "next_above": 9, "first_write": created,
         "newest_state": ("abc", "active"), "head_tombstoned_at": None,
         "head_expires_at": None},
        {**key_cols, "head": 1, "newest": 9, **blank, "first_write": created,
         "newest_state": ("", ""), "head_tombstoned_at": NOW, "head_expires_at": None},
        {**key_cols, "memory_key": "lagging", "head": 1, "newest": 4, **blank,
         "first_write": created, "newest_state": ("", ""), "head_tombstoned_at": None,
         "head_expires_at": NOW},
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
    assert bounds == {KEY: _bounds(7, next_above=9, first_write=created)}
    assert heads == {
        KEY: Head(9, NOW, None, created),
        lagging: Head(4, None, NOW, created),
    }


async def test_a_served_value_passes_the_probe_and_a_refused_one_is_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(monkeypatch, "none", served=True)
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert read.answers["k"].serves_value is True

    async def _refused(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(past_time.refusal_store, "refused_sized", _refused)
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    answer = read.answers["k"]
    assert answer.refused is True and answer.serves_value is False and answer.found is True


async def test_a_served_read_sends_four_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read that serves a key under the identity asked sends four statements: the
    versions; the bounds, the heads and the namespace's directory row; the erasure
    ledger with the sizes of the refusal probe; and the probe's digest match."""
    from server.memory.app.search import pg_validation
    from server.memory.store import past_time as store
    from tests.unit.ch_fake import RecordingCH

    version = INSTANTS.record_ns - 1
    created = NOW - timedelta(days=1)
    key_cols = dict(zip(("agent", "user_id", "session_id", "memory_key"), KEY, strict=True))
    blank = {"last_delete": 0, "next_above": 0, "high": 0, "anonymized_through": 0,
             "first_write": created, "head_tombstoned_at": None, "head_expires_at": None}  # fmt: skip
    legs = [
        {**key_cols, "head": 0, "newest": version, **blank, "newest_state": ("abc", "active")},
        {**key_cols, "head": 1, "newest": version, **blank, "newest_state": ("", "")},
        {**dict.fromkeys(key_cols, ""), "head": 2, "newest": 0, **blank,
         "newest_state": ("", "")},
    ]  # fmt: skip

    def _answer(sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM loom.memory_versions FINAL" in sql:
            return [key_cols]
        # No erasure, no refusal size and no digest matches.
        return legs if "FROM loom.memory FINAL" in sql else []

    async def _admitted(*_a: Any, **_k: Any) -> bool:
        return False

    ch = RecordingCH().on("", _answer).install(monkeypatch, "server.memory.app.past_time")
    monkeypatch.setattr(store, "_hydrate", lambda _r: _row(version))
    monkeypatch.setattr(pg_validation, "admit", _admitted)
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k"], INSTANTS)
    assert read.answers["k"].serves_value is True
    sent = [" ".join(s.sql.split()) for s in ch.calls]
    assert len(sent) == 4, sent
    versions, bounds, ledger, match = sent
    assert "FROM loom.memory_versions FINAL" in versions
    for table in ("loom.memory_versions", "loom.memory FINAL", "loom.namespaces FINAL"):
        assert f"FROM {table}" in bounds
    # The ledger leg is the erasure fence's own predicate, and the probe's legs keep
    # the probe's scope clause and its bound on the length.
    assert "FROM loom.erasure_requests FINAL WHERE org = {org:String} AND (status !=" in ledger
    assert "scope_type NOT IN ('namespace', 'user_id')" in ledger
    assert "FROM loom.memory_refusals WHERE org={org:String} AND ((scope_kind IN" in ledger
    assert "user_id={uid_0:String}" in ledger and "units <= {max_0:UInt32}" in ledger
    assert "{uid:String}" not in ledger.split("FROM loom.memory_refusals", 1)[1]
    assert "FROM loom.memory_refusals" in match and "{candidates:" in match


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
        return dict.fromkeys(keys, _bounds(version)), dict.fromkeys(keys, _head(version)), None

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


async def test_the_folded_statement_splits_the_ledger_from_each_probes_sizes() -> None:
    """One statement answers the erasure ledger and the sizes of each refusal probe: a
    row of leg -1 is an erasure, and a row of leg N is a size the N-th probe's scope
    holds (0 for an anchor). A size that reached no probe would leave the digest match
    no passage length to look for, and a text that contains a deleted passage would be
    served."""
    from server.memory.store import past_time as store
    from server.memory.store.refusals import read_probe

    rows = [
        {"probe": -1, "units": -1, "scope_type": "user_id", "scope_value": "bob"},
        {"probe": 0, "units": 3, "scope_type": "", "scope_value": ""},
        {"probe": 1, "units": 0, "scope_type": "", "scope_value": ""},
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
    assert read == ([("user_id", "bob")], [[3], [0]])
    assert len(sent) == 1
    sql, params = sent[0]
    # Each probe's legs carry its position and bind its own user.
    assert "toInt32(0) AS probe" in sql and "toInt32(1) AS probe" in sql
    assert (params["uid_0"], params["uid_1"]) == ("alice", "-")


async def test_a_group_beyond_the_folded_statement_is_probed_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The statement that reads the ledger carries the sizes of at most
    `PROBES_PER_STATEMENT` groups. A read that serves keys of more users probes each
    further group whole, so its text is matched as the others are."""
    from server.memory.store import past_time as store

    _stub(monkeypatch, "none")
    version = INSTANTS.record_ns - 1
    users = store.PROBES_PER_STATEMENT + 1
    ids = {f"k{n}": ("a", f"u{n}", "-", f"k{n}") for n in range(users)}
    last = f"k{users - 1}"
    probed: list[tuple[Any, list[Any], bool]] = []

    async def _holders(*_a: Any, **_k: Any) -> Any:
        return ids

    async def _versions(*_a: Any, **_k: Any) -> Any:
        return {
            key_id: [_row(version, user_id=key_id[1], memory_key=key, value=f"text of {key}")]
            for key, key_id in ids.items()
        }

    async def _bounds_heads(*_a: Any, **_k: Any) -> Any:
        keys = list(ids.values())
        return dict.fromkeys(keys, _bounds(version)), dict.fromkeys(keys, _head(version)), None

    async def _ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        assert [p.key[2] for p in probes] == [f"u{n}" for n in range(store.PROBES_PER_STATEMENT)]
        return [], [[] for _ in probes]

    async def _whole(_ch: Any, key: Any, values: list[Any], *, erasure_only: bool) -> bool:
        probed.append((key, list(values), erasure_only))
        return True

    monkeypatch.setattr(past_time.store, "holders_at", _holders)
    monkeypatch.setattr(past_time.store, "versions_at", _versions)
    monkeypatch.setattr(past_time.store, "bounds_and_heads", _bounds_heads)
    monkeypatch.setattr(past_time.store, "ledger_and_sizes", _ledger)
    monkeypatch.setattr(past_time.refusal_store, "refused_values", _whole)
    read = await past_time.read_keys("o", "ns", ("*", "-", "-"), list(ids), INSTANTS)
    assert probed == [(("o", "ns", f"u{users - 1}"), [f"text of {last}"], False)]
    assert read.answers[last].refused is True and read.answers[last].serves_value is False
    assert [k for k, answer in read.answers.items() if answer.serves_value] == list(ids)[:-1]


async def test_the_read_answers_when_every_statement_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub(monkeypatch, "none")
    read = await past_time.read_keys("o", "ns", ("a", "-", "-"), ["k", "k"], INSTANTS)
    assert list(read.answers) == ["k"]
    assert read.answers["k"].verdict == "no_recorded_assertion"
    assert read.coverage.namespace == "ns" and read.coverage.todays == ["access"]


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


@pytest.mark.parametrize(
    ("scope_kind", "kept"),
    [(None, ["mine", "theirs", "other-session"]), ("own_user", ["mine", "other-session"]),
     ("own_session", ["mine"])],
)  # fmt: skip
async def test_under_the_postgres_authority_the_heads_are_cut_to_the_callers_scope(
    monkeypatch: pytest.MonkeyPatch, scope_kind: str | None, kept: list[str]
) -> None:
    """The authority's read is by exact key and applies no read scope, so the head read drops
    a head outside it: a token narrowed to one user or one session gets no head, and so
    no history, of another's key. A deleted head is asked for too."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
    from server.memory.store import past_time as store

    owners = {"mine": ("u-1", "s-1"), "theirs": ("u-2", "s-1"), "other-session": ("u-1", "s-2")}
    asked: list[Any] = []

    async def _heads_by_keys(keys: list[Any], **kw: Any) -> dict[Any, dict[str, Any]]:
        asked.append((list(keys), kw))
        return {
            key: {
                "memory_id": "00000000-0000-0000-0000-00000000000a",
                "org": key[0],
                "namespace": key[1],
                "agent": key[2],
                "user_id": key[3],
                "session_id": key[4],
                "memory_key": key[5],
                "memory_type": "semantic",
                "value": "v",
                "confidence": 1.0,
                "version": 7,
                "pinned": False,
                "created_at": NOW - timedelta(days=1),
                "tombstoned_at": NOW if key[5] == "mine" else None,
            }
            for key in keys
        }

    async def _no_bounds(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(store.pg, "enabled", lambda: True)
    monkeypatch.setattr(store.pg_memory, "heads_by_keys", _heads_by_keys)
    scope = (
        WHOLE_NAMESPACE
        if scope_kind is None
        else ReadFilters(scope=scope_kind, user_id="u-1", session_id="s-1")  # type: ignore[arg-type]
    )
    ids = [("a", user, session, key) for key, (user, session) in owners.items()]
    monkeypatch.setattr(store, "_bounds", _no_bounds)
    _, heads, registration = await store.bounds_and_heads("o", "ns", ids, 8, scope=scope)
    assert registration is None  # no memory window applies under the authority
    assert sorted(key[3] for key in heads) == sorted(kept)
    assert asked == [([("o", "ns", *i) for i in ids], {"include_tombstoned": True})]
    assert heads[("a", "u-1", "s-1", "mine")] == Head(7, NOW, None, NOW - timedelta(days=1))
