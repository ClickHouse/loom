"""A decision key's state, what a reader may read of it and how a write resolves a
reference to it (`server.memory.app.decision_targets`), over a fake store."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import leases, request_work, rmt_carry
from server.core.errors import AuthInsufficientError
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.knowledge.app import source_claims
from server.memory.app import decision_targets as dt
from server.memory.app import upstream
from server.memory.domain.decision_digest import claims_digest, outcome_digest
from server.memory.domain.upstream import Version
from server.memory.store import records, upstream_reads
from server.memory.store.past_time import KeyId
from server.memory.store.records import DecisionRecord, RecordHistory, ScopedRow
from server.observability.event_args import request_work_columns
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from server.transport.http import server_timing_header
from tests.unit import source_claims_fake
from tests.unit.clock_fake import ManualClock
from tests.unit.principals import acting_as, principal
from tests.unit.source_claims_fake import FakeLeases

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
NOW = T0 + timedelta(days=1)
NS = "team"
D = "decision:" + "a" * 16
D2 = "decision:" + "b" * 16
D3 = "decision:" + "c" * 16
D4 = "decision:" + "d" * 16
PAYLOAD = {
    "category": "deploy",
    "scenario": "How releases roll out",
    "outcome": "Blue-green",
    "reasoning": "Rollback in seconds.",
    "alternatives": ["canary — rejected: no split"],
}
OWN_A = ReadFilters(scope="own_user", user_id="A", session_id=None)


def ver(key: str, mid: str, minutes: float, *, user: str = "-", **kw: Any) -> Version:
    stamp = T0 + timedelta(minutes=minutes)
    fields: dict[str, Any] = {
        "memory_key": key,
        "memory_id": mid,
        "agent": "a",
        "user_id": user,
        "session_id": "-",
        "version": int(stamp.timestamp() * 1e9),
        "stamped_at": stamp,
        "content_sha256": "h1",
        "actor": "human:ann",
        "memory_type": "decision",
    }
    return Version(**(fields | kw))


def record(key: str, payload: dict[str, Any], *, user: str = "-", **kw: Any) -> DecisionRecord:
    fields: dict[str, Any] = {
        "memory_key": key,
        "record_json": json.dumps(payload),
        "created_at": T0.replace(tzinfo=None),
        "proposed": False,
        "record_id": "r1",
        "identity": ("a", user, "-"),
    }
    return DecisionRecord(**(fields | kw))


def history(payload: dict[str, Any], *, ordinal: int = 1, user: str = "-") -> RecordHistory:
    return RecordHistory(ordinal, json.dumps(payload), T0.replace(tzinfo=None), user, "-", 1, False)


class Store:
    """The decision rows, records and grants of an org, per namespace."""

    def __init__(self) -> None:
        self.versions: dict[str, list[Version]] = {}
        self.heads: dict[str, dict[tuple[str, KeyId], tuple[str, int]]] = {}
        self.active: dict[str, list[DecisionRecord]] = {}
        self.history: dict[str, dict[str, RecordHistory]] = {}
        self.ids: dict[str, str] = {}
        self.rows: dict[str, dict[str, list[ScopedRow]]] = {}
        self.holders: dict[str, list[str]] = {}
        self.viewer: set[str] = {NS}
        self.id_reads: list[list[str]] = []

    async def read_keys(
        self, org: str, namespace: str, keys: list[str], *, scope: ReadFilters
    ) -> upstream.KeysRead:
        held = [
            v
            for v in self.versions.get(namespace, [])
            if row_in_read_scope(scope, v.user_id, v.session_id)
        ]
        versions = {k: [v for v in held if v.memory_key == k] for k in keys}
        # Counted as the real read is: the ladder's rows and bytes grow with the versions it
        # reads, and a moved row sends the moves read.
        counted(sum(map(len, versions.values())))
        if any(v.moved_from for vs in versions.values() for v in vs):
            counted(1)
        return upstream.KeysRead(versions, set(), dict(self.heads.get(namespace, {})))

    async def record_history(self, org: str, namespace: str, keys: list[str], **_: Any):
        return {k: h for k, h in self.history.get(namespace, {}).items() if k in keys}

    async def active_records(self, org: str, namespace: str, keys: list[str], **_: Any):
        found = [r for r in self.active.get(namespace, []) if r.memory_key in keys]
        # Read whoever wrote them: the rows grow with every record at the keys.
        counted(len(found))
        return found

    async def keys_of_ids(
        self, org: str, namespace: str, ids: list[str], *, scope: ReadFilters, **_: Any
    ) -> dict[str, str]:
        """The key of each of `ids` whose row lies in `scope`, judged by the row's versions;
        any id `ids` maps, under the whole namespace."""
        self.id_reads.append(list(ids))
        held = {
            v.memory_id
            for v in self.versions.get(namespace, [])
            if row_in_read_scope(scope, v.user_id, v.session_id)
        }
        return {i: self.ids[i] for i in ids if i in self.ids and (not scope.narrowed or i in held)}

    async def rows_in_scope(
        self, org: str, namespace: str, keys: list[str], *, scope: ReadFilters, **_: Any
    ) -> dict[str, list[ScopedRow]]:
        out: dict[str, list[ScopedRow]] = {}
        for k in keys:
            rows = self.rows.get(namespace, {}).get(k, [])
            if mine := [r for r in rows if row_in_read_scope(scope, r.user_id, r.session_id)]:
                out[k] = mine
        return out

    async def namespaces_holding(self, org: str, key: str, *, limit: int, **_: Any) -> list[str]:
        return self.holders.get(key, [])[:limit]

    async def row_in_scope(self, org: str, namespace: str, *_: Any, **__: Any) -> bool:
        return namespace in self.viewer


def counted(rows: int) -> None:
    """One statement of the fake store, noted on the request's bag as `ch.py` notes one."""
    request_work.note_ch_summary(
        {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000 * (rows + 1)}
    )


def store_figures(bag: request_work.RequestWork) -> tuple[dict[str, str], str]:
    """The ledger row's request columns and the `Server-Timing` a request that reads the
    whole namespace would carry, from `bag`."""
    with request_work.bind(bag):
        return request_work_columns(bag), server_timing_header(1, narrowed=False)


@contextmanager
def admitted(scope: ReadFilters, op: str = "knowledge.get") -> Iterator[request_work.RequestWork]:
    """A request for `op` admitted under `scope` as the transports admit one
    (`gates.read_scope`): its bag bound, its token acting and `scope` bound as its read
    scope. A narrowed scope's token is pinned to its user; the bag is the request's."""
    claims = {"read_user_id": scope.user_id} if scope.narrowed else {}
    auth = principal("viewer", org="o", namespaces=(NS,), **claims)
    decl = OPERATIONS_BY_NAME[op]
    bag = request_work.RequestWork()
    with request_work.bind(bag), acting_as(auth):
        gates.read_scope(decl, auth, decl.input_model.model_construct(org="o", namespace=NS))
        yield bag


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()
    monkeypatch.setattr(upstream, "read_keys", s.read_keys)
    monkeypatch.setattr(records, "decision_record_history", s.record_history)
    monkeypatch.setattr(records, "active_decision_records", s.active_records)
    monkeypatch.setattr(records, "decision_rows_in_scope", s.rows_in_scope)
    monkeypatch.setattr(records, "namespaces_holding", s.namespaces_holding)
    monkeypatch.setattr(upstream_reads, "keys_of_ids", s.keys_of_ids)
    monkeypatch.setattr(dt, "row_in_scope", s.row_in_scope)
    return s


async def state(key: str = D, **kw: Any) -> dt.KeyState:
    found = await dt.key_states("o", NS, [key, "fact/other"], now=NOW, **kw)
    assert set(found) == {key}  # a key that is no decision key is dropped
    return found[key]


async def test_departure_superseded_names_the_successor_key(store: Store) -> None:
    store.versions[NS] = [
        ver(D, "m1", 0),
        ver(D, "m1", 10, status="superseded", superseded_by="m2"),
        ver(D2, "m2", 10),
    ]
    store.ids = {"m2": D2}
    found = await state()
    assert (found.live, found.departure, found.successor_key) == (False, "superseded", D2)
    assert found.changed_at == (T0 + timedelta(minutes=10)).replace(tzinfo=None)
    assert found.exists and not found.lagging


async def test_a_superseded_key_names_no_successor_that_is_not_a_decision_key(
    store: Store,
) -> None:
    store.versions[NS] = [ver(D, "m1", 0), ver(D, "m1", 10, status="superseded", superseded_by="f")]
    store.ids = {"f": "fact/kept"}
    found = await state()
    assert (found.departure, found.successor_key) == ("superseded", "")


async def test_departure_expired_and_retired(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0, valid_to=T0 + timedelta(minutes=5))]
    expired = await state()
    assert (expired.live, expired.departure) == (False, "expired")
    assert expired.changed_at == (T0 + timedelta(minutes=5)).replace(tzinfo=None)
    store.versions[NS] = [
        ver(D, "m1", 0),
        ver(D, "m1", 20, tombstoned_at=T0 + timedelta(minutes=20)),
    ]
    retired = await state()
    assert (retired.live, retired.departure, retired.successor_key) == (False, "retired", "")


async def test_a_key_never_live_has_no_departure(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0, status="proposed")]
    found = await state()
    assert (found.exists, found.live, found.departure) == (True, False, None)


async def test_a_postgres_head_counts_live_and_lagging(store: Store) -> None:
    store.heads[NS] = {(NS, ("a", "u1", "-", D)): ("m9", 99)}
    found = await state()
    assert (found.exists, found.live, found.lagging) == (True, True, True)
    assert (found.last_user_id, found.team_live, found.departure) == ("u1", False, None)


async def test_the_newest_lagging_head_names_the_last_user(store: Store) -> None:
    # Two heads the history lacks: u2's is the newer, whatever the identities' order.
    store.heads[NS] = {
        (NS, ("a", "u1", "-", D)): ("m1", 50),
        (NS, ("a", "u2", "-", D)): ("m2", 90),
    }
    assert (await state()).last_user_id == "u2"
    # A head newer than the newest live row the history holds names its own user.
    store.versions[NS] = [ver(D, "m3", 0, user="u3")]
    store.heads[NS] = {(NS, ("a", "u4", "-", D)): ("m4", ver(D, "m3", 5).version)}
    found = await state()
    assert (found.live, found.lagging, found.last_user_id) == (True, True, "u4")


async def test_team_row_and_last_user(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0), ver(D, "m2", 5, user="u1")]
    both = await state()
    assert (both.live, both.team_live, both.last_user_id) == (True, True, "u1")
    store.versions[NS] = [
        ver(D, "m2", 5, user="u1"),
        ver(D, "m2", 9, user="u1", status="superseded"),
    ]
    gone = await state()
    assert (gone.live, gone.team_live, gone.last_user_id) == (False, False, "u1")


async def test_a_key_with_no_record_has_no_digest_or_stage(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0)]
    found = await state()
    assert (found.claims, found.outcome, found.stage, found.ordinal) == ("", "", "", 0)
    assert found.changed_at is None and found.digest == ""


async def test_digests_from_the_active_record_and_its_stage(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0)]
    done = PAYLOAD | {"realized_outcome": "Shipped", "success": True}
    store.active[NS] = [record(D, done, proposed=True)]
    store.history[NS] = {D: history(PAYLOAD, ordinal=2)}
    found = await state()
    assert (found.claims, found.outcome) == (claims_digest(done), outcome_digest(done))
    assert found.digest == found.claims + found.outcome and len(found.digest) == 64
    # A proposal with an outcome recorded was acted on.
    assert (found.stage, found.success, found.ordinal) == ("decided", True, 2)
    assert found.changed_at == T0.replace(tzinfo=None)


async def test_digests_from_the_newest_history_when_no_record_is_active(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0), ver(D, "m1", 5, tombstoned_at=T0)]
    store.history[NS] = {D: history(PAYLOAD, ordinal=3)}
    found = await state()
    assert (found.claims, found.outcome) == (claims_digest(PAYLOAD), outcome_digest(PAYLOAD))
    assert (found.stage, found.ordinal, found.success) == ("", 3, None)


async def test_an_erased_key_does_not_exist(store: Store) -> None:
    found = await state()
    assert (found.exists, found.live, found.last_user_id, found.departure) == (
        False,
        False,
        "",
        None,
    )


async def test_fingerprint_moves_with_a_late_lower_version(store: Store) -> None:
    store.versions[NS] = [ver(D, "mA", 20)]
    before = await state()
    # The team row's version was stamped at 12 but reached the history after A's at 20.
    store.versions[NS] = [ver(D, "mA", 20), ver(D, "mB", 12)]
    after = await state()
    assert before.fingerprint != after.fingerprint
    assert max(v.version for v in store.versions[NS]) == ver(D, "mA", 20).version
    assert len(after.fingerprint) == dt.FINGERPRINT_HEX


async def test_fingerprint_ignores_order_and_moves_with_a_record(store: Store) -> None:
    rows = [ver(D, "m1", 0), ver(D, "m1", 5), ver(D, "m2", 7)]
    store.versions[NS] = rows
    store.history[NS] = {D: history(PAYLOAD)}
    first = await state()
    store.versions[NS] = list(reversed(rows))
    assert (await state()).fingerprint == first.fingerprint
    store.history[NS] = {D: history(PAYLOAD, ordinal=2)}
    assert (await state()).fingerprint != first.fingerprint


async def test_key_state_times_are_naive_utc(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0), ver(D, "m1", 10, status="superseded")]
    store.active[NS] = [record(D2, PAYLOAD)]
    store.versions[NS] += [ver(D2, "m2", 10)]
    aware = await dt.key_states("o", NS, [D, D2], now=NOW)
    naive = await dt.key_states("o", NS, [D, D2], now=NOW.replace(tzinfo=None))
    assert aware == naive
    assert all(s.changed_at is not None and s.changed_at.tzinfo is None for s in aware.values())
    assert aware[D].departure == "superseded" and aware[D2].live


async def test_reader_view_is_unreadable_without_the_grant_or_outside_scope(
    store: Store,
) -> None:
    store.rows["other"] = {D: [ScopedRow("-", "-", "human:ann", 1, True)]}
    store.rows[NS] = {D: [ScopedRow("B", "-", "human:bob", 1, True)]}
    store.active[NS] = [record(D, PAYLOAD, user="B")]
    found = await dt.reader_view("o", [("other", D), (NS, D)], scope=OWN_A)
    assert found == {("other", D): dt.ReaderView(False), (NS, D): dt.ReaderView(False)}


async def test_reader_view_names_the_newest_writer_in_scope(store: Store) -> None:
    # D: recorded by ann through agent a, revised by alice (a new version of that row).
    store.rows[NS] = {
        D: [ScopedRow("-", "-", "human:alice", 2, True)],
        D3: [ScopedRow("A", "-", "human:carl", 3, True)],
    }
    store.active[NS] = [record(D, PAYLOAD), record(D3, PAYLOAD, user="A")]
    view = (await dt.reader_view("o", [(NS, D)]))[(NS, D)]
    assert (view.readable, view.writer, view.scenario) == (True, "human:alice", PAYLOAD["scenario"])
    # bob supersedes D with D2: D's row carries its columns forward, D2 is bob's.
    store.rows[NS][D] = [ScopedRow("-", "-", "human:alice", 3, False)]
    store.rows[NS][D2] = [ScopedRow("-", "-", "human:bob", 3, True)]
    store.active[NS] = [record(D2, PAYLOAD), record(D3, PAYLOAD, user="A")]
    store.history[NS] = {D: history(PAYLOAD)}
    found = await dt.reader_view("o", [(NS, D), (NS, D2)])
    assert found[(NS, D)].writer == "human:alice" and found[(NS, D)].stage == ""
    assert found[(NS, D2)].writer == "human:bob" and found[(NS, D2)].stage == "decided"
    # With no row in scope there is no writer.
    narrowed = await dt.reader_view("o", [(NS, D), (NS, D3)], scope=OWN_A)
    assert narrowed[(NS, D)] == dt.ReaderView(False)
    assert narrowed[(NS, D3)].writer == "human:carl"


async def test_reader_view_names_the_newest_version_among_the_rows_in_scope(
    store: Store,
) -> None:
    # The newest version is neither the first row nor the last one listed.
    store.rows[NS] = {
        D4: [
            ScopedRow("-", "-", "human:alice", 2, True),
            ScopedRow("B", "-", "human:carl", 7, True),
            ScopedRow("A", "-", "human:bob", 5, True),
        ]
    }
    store.active[NS] = [record(D4, PAYLOAD, user="A")]
    whole = await dt.reader_view("o", [(NS, D4)], scope=WHOLE_NAMESPACE)
    assert whole[(NS, D4)].writer == "human:carl"
    own = await dt.reader_view("o", [(NS, D4)], scope=OWN_A)
    assert own[(NS, D4)].writer == "human:bob"


async def test_reader_view_withholds_text_whose_writer_is_out_of_scope(store: Store) -> None:
    store.rows[NS] = {D: [ScopedRow("A", "-", "human:a", 1, True)]}
    done = PAYLOAD | {"realized_outcome": "Shipped", "success": False}
    store.active[NS] = [record(D, done, user="B")]
    assert (await dt.reader_view("o", [(NS, D)], scope=OWN_A))[(NS, D)] == dt.ReaderView(False)
    whole = (await dt.reader_view("o", [(NS, D)], scope=WHOLE_NAMESPACE))[(NS, D)]
    assert whole == dt.ReaderView(
        True,
        scenario=PAYLOAD["scenario"],
        outcome=PAYLOAD["outcome"],
        realized_outcome="Shipped",
        success=False,
        stage="decided",
        writer="human:a",
    )


async def test_a_refused_read_scope_reads_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.versions[NS] = [ver(D, "m1", 0)]
    store.rows[NS] = {D: [ScopedRow("-", "-", "human:ann", 1, True)]}

    def refused() -> ReadFilters:
        raise AuthInsufficientError("no scope")

    monkeypatch.setattr(dt, "request_scope", refused)

    async def reads(ns: str) -> bool:
        return True

    assert await dt.reader_view("o", [(NS, D)]) == {(NS, D): dt.ReaderView(False)}
    assert await dt.reader_states("o", [(NS, D)]) == {}
    found = await dt.resolve_refs("o", [(NS, D)], home_ns=NS, may_read_ns=reads, bare=[(NS, D)])
    assert found == {(NS, D): dt.Resolution("unknown")}
    assert await dt.namespace_hints("o", [D], home_ns=NS, may_read_ns=reads) == {D: ()}


async def test_reader_states_read_the_callers_rows_where_it_holds_the_grant(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A's own row at D was withdrawn while B's stands: for A the key left. A namespace A
    may not read is not read at all, so no statement there depends on its rows."""
    monkeypatch.setattr(dt, "request_scope", lambda: OWN_A)
    at = T0 + timedelta(minutes=10)
    store.versions[NS] = [
        ver(D, "mA", 0, user="A"),
        ver(D, "mA", 10, user="A", tombstoned_at=at),
        ver(D, "mB", 0, user="B"),
    ]
    store.versions["other"] = [ver(D, "m1", 0), ver(D, "m1", 10, tombstoned_at=at)]
    asked: list[tuple[str, ReadFilters]] = []
    read_keys = store.read_keys

    async def counted(org: str, namespace: str, keys: list[str], *, scope: ReadFilters) -> Any:
        asked.append((namespace, scope))
        return await read_keys(org, namespace, keys, scope=scope)

    monkeypatch.setattr(upstream, "read_keys", counted)
    found = await dt.reader_states("o", [(NS, D), ("other", D), (NS, "fact/x"), (NS, D)])
    assert set(found) == {(NS, D)} and asked == [(NS, OWN_A)]
    assert (found[(NS, D)].live, found[(NS, D)].departure) == (False, "retired")


async def test_resolve_refs_codes(store: Store) -> None:
    store.versions[NS] = [
        ver(D, "m1", 0),
        ver(D2, "m2", 0),
        ver(D2, "m2", 10, status="superseded", superseded_by="m1"),
    ]
    store.ids = {"m1": D}
    store.versions["other"] = [ver(D3, "m3", 0)]
    linked = await dt.resolve_refs("o", [(NS, D), ("other", D3)], home_ns=NS, may_read_ns=None)
    assert linked[(NS, D)].code == "linkable" and linked[(NS, D)].state is not None
    assert linked[("other", D3)] == dt.Resolution("own_namespace_only")

    async def reads(ns: str) -> bool:
        return ns == NS

    found = await dt.resolve_refs(
        "o", [(NS, D), (NS, D2), ("other", D3), (NS, D3)], home_ns=NS, may_read_ns=reads
    )
    assert found[(NS, D)].code == "linkable"
    gone = found[(NS, D2)]
    assert gone.code == "not_live" and gone.state is not None
    assert (gone.state.departure, gone.state.successor_key) == ("superseded", D)
    assert found[("other", D3)] == dt.Resolution("unknown")
    assert found[(NS, D3)] == dt.Resolution("unknown")


async def test_resolve_refs_judges_the_writers_rows_inside_its_scope(store: Store) -> None:
    store.versions[NS] = [
        ver(D, "mA", 0, user="A"),
        ver(D, "mA", 5, user="A", status="superseded", superseded_by="mT"),
        ver(D, "mB", 0, user="B"),
        ver(D2, "mT", 5),
    ]
    store.ids = {"mT": D2}
    store.heads[NS] = {(NS, ("a", "A", "-", D3)): ("m9", 9)}

    async def reads(ns: str) -> bool:
        return True

    found = await dt.resolve_refs(
        "o", [(NS, D), (NS, D2), (NS, D3)], home_ns=NS, may_read_ns=reads, scope=OWN_A
    )
    # B's live row is outside A's scope: A's own row at D left, superseded by a team row
    # A cannot read. The key's state is A's: how A's row left, naming no successor.
    assert found[(NS, D)].code == "not_live"
    left = found[(NS, D)].state
    assert left is not None and (left.live, left.departure) == (False, "superseded")
    assert left.successor_key == ""
    assert found[(NS, D2)] == dt.Resolution("unknown")
    # A head the history does not hold yet is live for its writer.
    assert found[(NS, D3)].code == "linkable"
    assert found[(NS, D3)].state is not None and found[(NS, D3)].state.lagging


async def test_resolve_refs_names_a_successor_only_inside_the_writers_scope(
    store: Store,
) -> None:
    """A writer's `not_live` state names the decision that superseded its row only when
    the row that superseded it lies in the writer's scope."""
    store.versions[NS] = [
        ver(D, "mA", 0, user="A"),
        ver(D, "mA", 5, user="A", status="superseded", superseded_by="mT"),
        ver(D2, "mT", 5),
    ]
    store.ids = {"mT": D2}

    async def reads(ns: str) -> bool:
        return True

    async def successor(scope: ReadFilters) -> str:
        found = await dt.resolve_refs("o", [(NS, D)], home_ns=NS, may_read_ns=reads, scope=scope)
        state = found[(NS, D)].state
        assert found[(NS, D)].code == "not_live" and state is not None
        return state.successor_key

    # The successor is a team row, outside A's scope.
    assert await successor(OWN_A) == ""
    assert await successor(WHOLE_NAMESPACE) == D2
    # Once the row that superseded A's is A's own, A is told of it.
    store.versions[NS][-1] = ver(D2, "mT", 5, user="A")
    assert await successor(OWN_A) == D2


async def test_a_narrowed_writer_reads_no_successor_of_rows_outside_its_scope(
    store: Store,
) -> None:
    """A's own row at D was withdrawn; B's was superseded later by a decision of theirs.
    A's write looks up no successor: the namespace's read names none under a narrowed
    scope, and A's own row was superseded by none."""
    store.versions[NS] = [
        ver(D, "mA", 0, user="A"),
        ver(D, "mA", 10, user="A", tombstoned_at=T0 + timedelta(minutes=10)),
        ver(D, "mB", 0, user="B"),
        ver(D, "mB", 20, user="B", status="superseded", superseded_by="mS"),
        ver(D3, "mS", 20, user="B"),
    ]
    store.ids = {"mS": D3}

    async def reads(ns: str) -> bool:
        return True

    found = await dt.resolve_refs("o", [(NS, D)], home_ns=NS, may_read_ns=reads, scope=OWN_A)
    left = found[(NS, D)].state
    assert found[(NS, D)].code == "not_live" and left is not None
    assert (left.departure, left.successor_key) == ("retired", "")
    assert store.id_reads == []


async def test_a_narrowed_writers_store_figures_are_the_same_whatever_rows_outside_its_scope_hold(
    store: Store,
) -> None:
    """A's own row at D was withdrawn and its row at D2 stands. The second world adds B's
    rows at both keys, one moved in from another key. The write reads the namespace's
    rows whoever wrote them, so its ladder's rows and bytes and the moves read follow
    B's rows: A's answer, its ledger row's store figures and `Server-Timing` must be the
    same in both worlds, a request admitted under A's narrowed scope holding them back. A
    writer that reads the whole namespace keeps its figures."""
    own = [
        ver(D, "mA", 0, user="A"),
        ver(D, "mA", 10, user="A", tombstoned_at=T0 + timedelta(minutes=10)),
        ver(D2, "mA2", 0, user="A"),
    ]
    others = [
        ver(D, "mB", 0, user="B"),
        ver(D, "mB", 20, user="B", status="superseded", superseded_by="mS"),
        ver(D3, "mS", 20, user="B"),
        ver(D2, "mB2", 5, user="B", moved_from=("mX", D4)),
    ]

    async def reads(ns: str) -> bool:
        return True

    async def written(rows: list[Version], scope: ReadFilters) -> tuple[Any, ...]:
        store.versions[NS] = rows
        with admitted(scope, "knowledge.add") as bag:
            found = await dt.resolve_refs(
                "o", [(NS, D), (NS, D2)], home_ns=NS, may_read_ns=reads, scope=scope
            )
        codes = {r: (f.code, f.state.departure if f.state else None) for r, f in found.items()}
        return (codes, *store_figures(bag))

    alone, beside = await written(own, OWN_A), await written(own + others, OWN_A)
    assert alone == beside
    assert alone[0] == {(NS, D): ("not_live", "retired"), (NS, D2): ("linkable", None)}
    assert "out_ch_statements" not in alone[1] and "ch;" not in alone[2]
    whole = await written(own, WHOLE_NAMESPACE)
    assert whole[1]["out_ch_statements"] == "2" and "ch;" in whole[2]


async def test_a_narrowed_readers_store_figures_are_the_same_whatever_records_outside_its_scope_hold(
    store: Store,
) -> None:
    """A's own rows at D and D2, and A's records there; D's row was withdrawn. The second
    world adds B's rows at both keys and B's older records there, which A cannot read. The
    views and states read the key's records whoever wrote them, so their rows and bytes
    follow B's records: A's answer, its ledger row's store figures and `Server-Timing`
    must be the same in both worlds, a request admitted under A's narrowed scope holding
    them back. A reader of the whole namespace keeps its figures."""
    gone = T0 + timedelta(minutes=10)
    own_versions = [
        ver(D, "mA", 0, user="A"),
        ver(D, "mA", 10, user="A", tombstoned_at=gone),
        ver(D2, "mA2", 0, user="A"),
    ]
    own_rows = {
        D: [ScopedRow("A", "-", "human:a", 2, False)],
        D2: [ScopedRow("A", "-", "human:a", 1, True)],
    }
    own_records = [
        record(D, PAYLOAD, user="A", record_id="rA"),
        record(D2, PAYLOAD, user="A", record_id="rA2"),
    ]
    earlier = T0.replace(tzinfo=None) - timedelta(days=1)
    other_records = [
        record(D, PAYLOAD | {"outcome": "Canary"}, user="B", record_id="rB", created_at=earlier),
        record(D2, PAYLOAD, user="B", record_id="rB2", created_at=earlier),
    ]
    other_versions = [ver(D, "mB", 0, user="B"), ver(D2, "mB2", 5, user="B")]
    other_rows = {k: [ScopedRow("B", "-", "human:b", 1, True)] for k in (D, D2)}

    async def read(scope: ReadFilters, *, others: bool) -> tuple[Any, ...]:
        store.versions[NS] = own_versions + (other_versions if others else [])
        store.rows[NS] = {k: own_rows[k] + (other_rows[k] if others else []) for k in own_rows}
        store.active[NS] = own_records + (other_records if others else [])
        with admitted(scope) as bag:
            views = await dt.reader_view("o", [(NS, D), (NS, D2)])
            states = await dt.reader_states("o", [(NS, D)])
        left = {r: (s.live, s.departure, s.claims) for r, s in states.items()}
        return (views, left, *store_figures(bag))

    alone, beside = await read(OWN_A, others=False), await read(OWN_A, others=True)
    assert alone == beside
    assert alone[0][(NS, D2)].readable and alone[1] == {
        (NS, D): (False, "retired", claims_digest(PAYLOAD))
    }
    assert "out_ch_statements" not in alone[2] and "ch;" not in alone[3]
    whole = await read(WHOLE_NAMESPACE, others=False)
    assert whole[2]["out_ch_statements"] == "3" and "ch;" in whole[3]


async def test_unknown_bare_key_names_three_readable_namespaces(store: Store) -> None:
    store.holders[D] = ["n1", "n2", NS, "n3", "n4", "n5"]
    for ns in ("n1", "n2", "n3", "n4", "n5"):
        store.rows[ns] = {D: [ScopedRow("-", "-", "human:ann", 1, True)]}

    async def reads(ns: str) -> bool:
        return ns in (NS, "n2", "n3", "n4", "n5")

    found = await dt.resolve_refs(
        "o", [(NS, D), (NS, D2)], home_ns=NS, may_read_ns=reads, bare=[(NS, D)]
    )
    assert found[(NS, D)] == dt.Resolution("unknown", elsewhere=("n2", "n3", "n4"))
    assert found[(NS, D2)] == dt.Resolution("unknown")


async def test_a_hint_walks_its_holders_past_the_home_namespace_up_to_its_bound(
    store: Store,
) -> None:
    held = [f"n{i:03}" for i in range(dt._HINT_HOLDERS_MAX + 5)]
    store.holders[D] = [NS, *held]
    store.rows = {ns: {D: [ScopedRow("-", "-", "human:ann", 1, ns == held[-1])]} for ns in held}
    store.rows[held[dt._HINT_HOLDERS_MAX - 1]] = {D: [ScopedRow("-", "-", "human:ann", 1, True)]}

    async def reads(ns: str) -> bool:
        return True

    found = await dt.namespace_hints("o", [D], home_ns=NS, may_read_ns=reads)
    # The last holder walked holds a live row; a holder past the bound is never read.
    assert found == {D: (held[dt._HINT_HOLDERS_MAX - 1],)}


async def test_a_hint_stops_walking_once_it_has_named_three(store: Store) -> None:
    """The walk's first batch names 3 holders, so it walks no further: the holder at place 9,
    two batches later, is never checked, though it holds a live row the caller reads."""
    held = [f"n{i:02}" for i in range(1, 3 * dt._HINT_HOLDERS_AT_ONCE + 1)]
    late = held[2 * dt._HINT_HOLDERS_AT_ONCE]
    store.holders[D] = held
    store.rows = {ns: {D: [ScopedRow("-", "-", "human:ann", 1, True)]} for ns in [*held[:3], late]}
    asked: list[str] = []

    async def reads(ns: str) -> bool:
        asked.append(ns)
        return True

    found = await dt.namespace_hints("o", [D], home_ns=NS, may_read_ns=reads)
    assert found == {D: tuple(held[:3])}
    assert late == "n09" and late not in asked


def _on_clock(monkeypatch: pytest.MonkeyPatch, clock: ManualClock, *modules: Any) -> None:
    """The walk's deadline (`decision_targets`) and each of `modules` read `clock`, the
    clock the test's loop runs on (`pg_clock`), which moves only while every task waits."""
    for module in (dt, *modules):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=clock.monotonic))


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("wait_s", [0.1, 1.2], ids=["shed", "slow"])
async def test_a_hint_pass_under_a_source_claim_ends_inside_the_claims_block(
    store: Store, monkeypatch: pytest.MonkeyPatch, pg_clock: ManualClock, wait_s: float
) -> None:
    """Five keys, each held by 100 namespaces: the first holds a live row the writer reads,
    the reads of the rest of the first batch fail at once, and those past it fail after
    `wait_s`, short as under load shedding or longer than what the claim leaves past the
    walk's deadline, so a walk of all of them outlasts the claim's 2 s block. Under the
    source's claim the walk stops `_HINT_CLAIM_RESERVE_S` before the block ends, cutting
    the reads under way: the pass ends inside the block, each of the four keys walked first
    names the holder it finished reading, and the fifth, whose walk would start past that
    point, names none: the time spent on the holders of the keys before it keeps it from
    naming one. The claim, its block and the walk run on the loop's manual clock, so the
    pass ends exactly at the walk's deadline, 1.5 s into the block."""
    _on_clock(monkeypatch, pg_clock, leases, rmt_carry, source_claims_fake)
    claims = FakeLeases.install(monkeypatch)
    claims.real_ttl_s = 5.0  # a block of 2 s
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.0)
    monkeypatch.setattr(dt, "_HINT_CLAIM_RESERVE_S", 0.5)
    keys = [D, D2, D3, D4, "decision:" + "e" * 16]
    first, held = "n000", [f"n{i:03}" for i in range(100)]
    slow = set(held[dt._HINT_HOLDERS_AT_ONCE :])
    store.holders = dict.fromkeys(keys, held)
    store.rows = {first: {k: [ScopedRow("-", "-", "human:ann", 1, True)] for k in keys}}
    rows_in_scope = store.rows_in_scope

    async def shed(org: str, namespace: str, keys: list[str], **kw: Any) -> Any:
        if namespace != first:
            await asyncio.sleep(wait_s if namespace in slow else 0)
            raise ConnectionError("no connection within the pool wait")
        return await rows_in_scope(org, namespace, keys, **kw)

    async def reads(ns: str) -> bool:
        return True

    monkeypatch.setattr(records, "decision_rows_in_scope", shed)
    began = pg_clock.t
    async with source_claims.holding_source("o", NS, "kb://doc.md"):
        found = await dt.namespace_hints("o", keys, home_ns=NS, may_read_ns=reads)
    assert pg_clock.t - began == pytest.approx(1.5)
    assert found == dict.fromkeys(keys[:4], (first,)) | {keys[4]: ()}


@pytest.mark.asyncio(loop_scope="function")
async def test_a_holder_cut_at_the_deadline_drops_none_its_batch_finished(
    store: Store, monkeypatch: pytest.MonkeyPatch, pg_clock: ManualClock
) -> None:
    """APART sorts before PEER in the walk's first batch, and its read runs past the walk's
    deadline, while PEER's finishes at once. The deadline cuts APART's read alone: the hint
    names PEER, as it does with no record at APART, and the pass ends at the deadline, on
    the loop's manual clock."""
    _on_clock(monkeypatch, pg_clock)
    monkeypatch.setattr(dt, "_HINT_WALK_S", 0.3)
    hidden, peer = "apart", "peer"
    store.rows = {peer: {D: [ScopedRow("-", "-", "human:ann", 1, True)]}}
    rows_in_scope = store.rows_in_scope

    async def slow(org: str, namespace: str, keys: list[str], **kw: Any) -> Any:
        if namespace == hidden:
            await asyncio.sleep(5)
        return await rows_in_scope(org, namespace, keys, **kw)

    async def reads(ns: str) -> bool:
        return True

    monkeypatch.setattr(records, "decision_rows_in_scope", slow)
    got, took = {}, {}
    for case, holders in {"alone": [peer], "beside": [hidden, peer]}.items():
        store.holders[D] = holders
        began = pg_clock.t
        got[case] = await dt.namespace_hints("o", [D], home_ns=NS, may_read_ns=reads)
        took[case] = pg_clock.t - began
    assert got["beside"] == got["alone"] == {D: (peer,)}
    assert took == {"alone": 0.0, "beside": pytest.approx(0.3)}


@pytest.mark.parametrize("hidden_by", ["reach", "read scope"])
async def test_holders_a_hint_does_not_name_take_no_place_of_one_it_names(
    store: Store, hidden_by: str
) -> None:
    """12 holders sort before PEER, more than a walk of the first 10 would check, over three
    of the walk's batches: each a namespace the caller cannot reach or one whose only row
    at the key is another user's, outside the caller's read scope. The hint names PEER past
    them, as it does with none of them: no row the caller cannot read keeps it from naming
    a namespace it reads."""
    peer, hidden = "peer", [f"a{i:03}" for i in range(12)]
    store.rows[peer] = {D: [ScopedRow("A", "-", "human:ann", 1, True)]}
    for ns in hidden:
        store.rows[ns] = {D: [ScopedRow("B", "-", "human:bob", 1, True)]}

    async def reads(ns: str) -> bool:
        return ns == peer or (hidden_by == "read scope" and ns in hidden)

    got = {}
    for case, holders in {"alone": [peer, NS], "beside": [*hidden, peer, NS]}.items():
        store.holders[D] = holders
        got[case] = await dt.namespace_hints("o", [D], home_ns=NS, may_read_ns=reads, scope=OWN_A)
    assert got["beside"] == got["alone"] == {D: (peer,)}


async def test_namespace_hints_alone(store: Store) -> None:
    store.holders = {D: ["n1", "n2", NS, "n3", "n4"], D2: [NS]}
    store.rows = {
        "n1": {D: [ScopedRow("-", "-", "human:ann", 1, True)]},
        "n2": {D: [ScopedRow("-", "-", "human:ann", 1, True)]},
        "n3": {D: [ScopedRow("-", "-", "human:ann", 1, False)]},  # not live
        "n4": {D: [ScopedRow("-", "-", "human:ann", 1, True)]},
    }

    async def reads(ns: str) -> bool:
        await asyncio.sleep(0)
        return ns != "n2"

    found = await dt.namespace_hints("o", [D, D2, "fact/x"], home_ns=NS, may_read_ns=reads)
    assert found == {D: ("n1", "n4"), D2: ()}
