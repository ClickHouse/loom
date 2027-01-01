"""An extraction's rows stored apart for the per-item reads that attribute the call
(`WorkflowState.apart`): each is linked to its evidence by the id its result names, since
a read by the call's identity does not find it, under the namespace it is stored in, a
failed link is recorded for repair under that namespace, its user and its id, and no
projection served to every reader of the target names it (a raw-turn chunk's parent, a
typed record). The turns of a call they attribute are stored with its facts: evidence rows
and raw-turn chunks in the derived shadow under the call's user, each chunk with its label
and one of the facts as its parent, which a person erasure of a fact takes whichever user
the fact is stored under; an unattributed call's turns stay in the target."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import instances, label_scope
from server.core.naming import shadow_of
from server.memory.api.models_bulk import (
    MemoryBulkSetOutput,
    MemorySetFromMessagesInput,
    _BulkSetResult,
)
from server.memory.app.extract.evidence import ApartLink
from server.memory.app.labels import Attribution
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain.labels import LabelSet
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    KeptCH,
    LocalCH,
    ddl,
    ddl_less_vector_codec,
    view,
)
from tests.unit.clock_fake import ManualClock
from tests.unit.test_set_from_messages_fail_closed import _stub_projections

TEXT = "Spent 4.50 on snacks."


@pytest.fixture(autouse=True)
def _no_refused_intake(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.memory.store.refusals.check_intake", AsyncMock())


@pytest.fixture(autouse=True)
def _fleet_erases_turns_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every live replica erases the turns a capture stores apart
    (`label_scope.CAPTURE_TURNS_MIGRATION`); any other mark reads as it would."""
    real = instances.fleet_at_cached

    async def fleet_at_cached(migration: int) -> bool:
        return migration == label_scope.CAPTURE_TURNS_MIGRATION or await real(migration)

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)


def _kept(person: str) -> LabelSet:
    """The label of rows kept in `person`'s own scope, which stores them apart."""
    return LabelSet((label_scope.kept_entry(person),), (), "person", "person")


# A result row's answer for a fact kept in its person's own scope.
KEPT_FOR_P = {
    "reason": "derived_from_mirror",
    "message": "Kept in your own memories.",
    "kept_in": {"namespace": "n", "user_id": "p1"},
}


async def project(
    request: MemorySetFromMessagesInput,
    msgs: list[dict[str, Any]],
    state: WorkflowState,
    evidence_ids: list[str],
    turns: Any,
) -> int:
    """`handler._project_extraction` over `state`, handed its result rows and the links of
    those stored apart as the handler hands them."""
    from server.memory.app.extract import handler

    written = [_BulkSetResult.model_validate(w) for w in state.written]
    links = handler._apart_links(written, state.apart, request.user_id, state.stored_labels)
    return await handler._project_extraction(
        request, msgs, state, evidence_ids, turns, written=written, apart_links=links
    )


class Linked:
    """The keys `_link_written_memories_to_evidence` reads, and the links of rows stored
    apart it was handed."""

    def __init__(self) -> None:
        self.keys: list[list[str]] = []
        self.apart: list[list[Any]] = []

    async def __call__(self, _input: Any, keys: list[str], _ids: Any, **kw: Any) -> int:
        self.keys.append(list(keys))
        self.apart.append(list(kw.get("apart_links") or []))
        return 0


async def test_a_fact_stored_apart_is_linked_by_id_and_parents_no_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a fact stored apart is linked to its evidence through the read by the
    call's identity, which does not find it in the target's derived shadow, or is a
    raw-turn chunk's parent, which every reader of the session reads; a result that stored
    no row (version 0) is linked to nothing. Each link names the user its row is kept for,
    the version the write stored and, where the write answered them, that version's label
    columns."""
    from server.memory.app.extract import handler

    parents: list[list[str]] = []

    async def write_chunks(
        _input: Any, _msgs: Any, *, parent_memory_keys: list[str], **_: Any
    ) -> None:
        parents.append(parent_memory_keys)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    linked = Linked()
    monkeypatch.setattr(handler, "write_memory_chunks", write_chunks)
    monkeypatch.setattr(handler, "_link_written_memories_to_evidence", linked)
    monkeypatch.setattr(handler, "_write_session_summary", nothing)
    request = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", session_id="s1", messages=[{"content": TEXT}]
    )
    state = WorkflowState(
        written=[
            {"memory_key": "served", "memory_id": "m1", "version": 1},
            {"memory_key": "kept", "memory_id": "m2", "version": 4, "withheld": KEPT_FOR_P},
            {"memory_key": "labelled", "memory_id": "m3", "version": 5, "withheld": None},
            {"memory_key": "unchanged", "memory_id": "", "version": 0},
        ],
        apart=frozenset({"kept", "labelled", "unchanged"}),
        stored_labels={"m2": (11, ())},
    )
    await project(request, [{"role": "user", "content": TEXT}], state, [], handler._Turns(request))
    assert parents == [["served"]]
    assert linked.keys == [["served"]]
    assert linked.apart == [
        [
            ApartLink("kept", "m2", "p1", 4, (11, ())),
            ApartLink("labelled", "m3", request.user_id, 5, None),
        ]
    ]


def _head(key: str, memory_id: str, version: int) -> SimpleNamespace:
    """A row stored apart as its recheck reads its head again, at `version`."""
    return SimpleNamespace(
        memory_key=key,
        memory_id=memory_id,
        version=version,
        agent="a",
        user_id="x",
        session_id="s1",
        tombstoned_at=None,
    )


async def _none_in_the_target(keys: list[Any], **kw: Any) -> dict[Any, Any]:
    """The recheck's read of the rows' keys in the target: none holds a newer version."""
    return {}


async def test_a_fact_stored_apart_is_linked_under_the_namespace_it_is_stored_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the evidence of a fact stored apart is linked under the target: a user's
    erasure (`user_key_pairs`), its residue census and search's evidence count key a row's
    links by the namespace and key it is stored under, so the link would outlive the erased
    row and count toward another user's row of the key in the target."""
    from types import SimpleNamespace

    from server.memory.app import evidence, labels
    from server.memory.app.extract import evidence as ev

    class Written:
        async def query_all(self, *_a: Any, **_k: Any) -> list[dict[str, str]]:
            return [{"memory_key": "served", "memory_id": "m1"}]

    linked: list[dict[str, Any]] = []

    async def link(**kw: Any) -> None:
        linked.append(kw)

    async def standing(org: str, ns: str, ids: list[str], **kw: Any) -> dict[str, Any]:
        """The row stored apart, read again once linked: still at the version stored, its
        id's one head."""
        return {i: [_head("kept", i, 1)] for i in ids}

    monkeypatch.setattr(ev, "get_client", Written)
    monkeypatch.setattr(evidence, "link_belief_sources", link)
    monkeypatch.setattr(evidence, "heads_of_ids_for_write", standing)
    monkeypatch.setattr(evidence, "memory_rows_by_identity_keys", _none_in_the_target)
    call = SimpleNamespace(org="o", namespace="n", agent="a", user_id="x", session_id="s1")
    n = await ev._link_written_memories_to_evidence(
        call, ["served"], ["e1"], apart_links=[ApartLink("kept", "m2", "x", 1, None)]
    )
    kept = _kept("x")
    rows = {(kw["namespace"], key, mid) for kw in linked for key, mid in kw["memory_links"]}
    assert rows == {("n", "served", "m1"), (labels.store_namespace("n", kept), "kept", "m2")}
    assert n == 2


async def test_a_failed_link_of_a_fact_stored_apart_is_recorded_for_repair_by_its_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed link of a fact stored apart loses its evidence for good: no
    failure is recorded, one is recorded under the target, whose retry reads the call's
    keys there, or under the call's user, which a user erasure of the row's person does not
    find; when it is recorded as `memory_belief_sources`, which an older build replays over
    every row of its keys; when it names not the version each row was stored at and that
    version's label columns, which decide what the retry links; or when that failure stops
    the links of the rows stored in the target."""
    from types import SimpleNamespace

    from server.memory.app import evidence
    from server.memory.app import projection_failures as pf
    from server.memory.app.extract import evidence as ev

    class Written:
        async def query_all(self, *_a: Any, **_k: Any) -> list[dict[str, str]]:
            return [{"memory_key": "served", "memory_id": "m1"}]

    linked: list[str] = []
    failures: list[dict[str, Any]] = []

    async def link(**kw: Any) -> None:
        if kw["namespace"] != "n":
            raise RuntimeError("insert failed")
        linked.append(kw["namespace"])

    async def record(_input: Any, **kw: Any) -> None:
        failures.append(kw)

    monkeypatch.setattr(ev, "get_client", Written)
    monkeypatch.setattr(evidence, "link_belief_sources", link)
    monkeypatch.setattr(ev, "record_input_projection_failure", record)
    call = SimpleNamespace(org="o", namespace="n", agent="a", user_id="-", session_id="s1")
    apart = [
        ApartLink("k1", "m2", "p1", 6, (3, ("e1#0:everyone",))),
        ApartLink("k2", "m3", "-", 7, None),
        ApartLink("k3", "m4", "p1", 8, (3, ())),
    ]
    n = await ev._link_written_memories_to_evidence(call, ["served"], ["e1"], apart_links=apart)
    assert (n, linked) == (1, ["n"])
    recorded = {
        (f["namespace"], f["user_id"], tuple(f["memory_keys"]), tuple(f["payload"]["memory_ids"]))
        for f in failures
    }
    assert recorded == {
        (shadow_of("n"), "p1", ("k1", "k3"), ("m2", "m4")),
        (shadow_of("n"), "-", ("k2",), ("m3",)),
    }
    assert {f["projection"] for f in failures} == {pf.BELIEF_SOURCES_APART}
    assert all(f["payload"]["evidence_ids"] == ["e1"] for f in failures)
    assert [f["payload"]["versions"] for f in failures] == [
        {
            "m2": {"version": 6, "label_set_id": 3, "reach_removed": ["e1#0:everyone"]},
            "m4": {"version": 8, "label_set_id": 3, "reach_removed": []},
        },
        {"m3": {"version": 7}},
    ]


# ClickHouse's head version of a key, or None where it holds no row of the key.
type _Published = Callable[[Any], int | None]
# The key of the labelled fact in the shadow, as the capture stores it.
_LABELLED = ("o", shadow_of("n"), "a", "u1", "s1", "labelled")


def _clickhouse_at(
    monkeypatch: pytest.MonkeyPatch,
    published: int | _Published,
    asked: list[Any],
    stored: Mapping[str, tuple[str, int, int]] | None = None,
) -> tuple[list[tuple[str, list[Any], bool]], ManualClock]:
    """Under the Postgres authority, ClickHouse's head of each key the capture asks about
    (recorded in `asked`, with whether it asked as private work) at version `published`,
    or as `published` answers for the key; each row stored apart, read again once linked,
    still at the version stored, `stored` (its id to its key, version and label set). The
    capture's wait runs on a manual clock. Returns each link written, as (namespace,
    [support type, key, id, refs], whether it was written as private work), and the
    clock."""
    import server.memory.store as memory_repo
    from server.core import diagnostics
    from server.memory.app import evidence
    from server.memory.app.extract import evidence as ev

    rows = stored or {"m3": ("labelled", 3, 7)}
    answer = published if callable(published) else lambda _key: published
    linked: list[tuple[str, list[Any], bool]] = []

    async def link(**kw: Any) -> None:
        spans = kw.get("evidence_spans_by_memory_key") or {}
        for key, mid in kw["memory_links"]:
            refs = spans.get(key) or [(e, 0, 0) for e in kw["evidence_ids"]]
            row = [kw["support_type"], key, mid, list(refs)]
            linked.append((kw["namespace"], row, diagnostics.codes_only()))

    async def heads(keys: list[Any], **kw: Any) -> dict[Any, int]:
        asked.extend((key, diagnostics.codes_only()) for key in keys)
        return {k: v for k in keys if (v := answer(k)) is not None}

    async def standing(org: str, ns: str, ids: list[str], **kw: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for i in ids:
            key, version, label = rows[i]
            head = vars(_head(key, i, version)) | {"label_set_id": label, "reach_removed": ()}
            out[i] = [SimpleNamespace(**head)]
        return out

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(ev, "asyncio", SimpleNamespace(sleep=clock.async_sleep))
    monkeypatch.setattr("server.core.pg.enabled", lambda: True)
    monkeypatch.setattr(memory_repo, "clickhouse_head_versions", heads)
    monkeypatch.setattr(evidence, "link_belief_sources", link)
    monkeypatch.setattr(evidence, "heads_of_ids_for_write", standing)
    monkeypatch.setattr(evidence, "memory_rows_by_identity_keys", _none_in_the_target)
    return linked, clock


def _waited_for_publication(clock: ManualClock, lane_pass: float = 0.1) -> None:
    """The capture's whole wait: a read after DUE_AFTER_S, then one after each of two lane
    passes, `lane_pass` seconds each (the default LOOM_PG_PUBLISH_INTERVAL_MS, 100)."""
    from server.memory.store import pg_memory

    assert clock.sleeps == [pg_memory.DUE_AFTER_S, lane_pass, lane_pass]


async def _capture(
    monkeypatch: pytest.MonkeyPatch, facts: Mapping[str, str]
) -> list[dict[str, Any]]:
    """A capture under `u1` in session `s1` that stores apart, at version 3 under label set
    7, a fact of each key of `facts` (the key to its memory id), each citing the second
    message, its turn `e2`; the repairs it records."""
    from server.memory.app.extract import evidence as ev
    from server.memory.app.extract import handler

    _stub_projections(monkeypatch)
    failures: list[dict[str, Any]] = []

    async def record(_input: Any, **kw: Any) -> None:
        failures.append(kw)

    monkeypatch.setattr(
        handler, "_link_written_memories_to_evidence", ev._link_written_memories_to_evidence
    )
    monkeypatch.setattr(ev, "record_input_projection_failure", record)
    msgs = [{"role": "user", "content": "hello"}, {"role": "user", "content": TEXT}]
    request = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", user_id="u1", session_id="s1", messages=msgs
    )
    state = WorkflowState(
        written=[
            {"memory_key": key, "memory_id": mid, "version": 3, "withheld": None}
            for key, mid in facts.items()
        ],
        apart=frozenset(facts),
        stored_labels={mid: (7, ()) for mid in facts.values()},
    )
    state.extracted_facts = [
        {"key": key, "value": TEXT, "source_message_indices": [1]} for key in facts
    ]
    await project(request, msgs, state, ["e1", "e2"], handler._Turns(request))
    return failures


@pytest.mark.parametrize("published", [2, 3], ids=["clickhouse_behind", "clickhouse_holds_it"])
async def test_a_capture_links_a_fact_stored_apart_once_clickhouse_holds_its_version(
    monkeypatch: pytest.MonkeyPatch, published: int
) -> None:
    """Under the Postgres authority a capture that read `legal` revises a fact stored apart
    at version 3, its write alone answering at its commit, with no `PublicationPending`.
    Fails when the capture links the fact while ClickHouse still holds version 2, whose
    label may admit readers the revision leaves out, and by which the readers judge the
    link; when it records the repair before `DUE_AFTER_S` and two lane passes have passed,
    or waits longer; when it records the repair without the turn and span it cites, which
    the repair would widen to every turn of the window; or when it reads ClickHouse or
    links outside private work, so the request's statements tell which version ClickHouse
    holds. Once ClickHouse holds version 3 the capture links the fact to that turn and span
    itself, at the first read."""
    from server.memory.app.extract import evidence as ev

    asked: list[Any] = []
    linked, clock = _clickhouse_at(monkeypatch, published, asked)
    failures = await _capture(monkeypatch, {"labelled": "m3"})
    if published == 3:
        assert failures == [] and clock.sleeps == []
        [(ns, (support, key, mid, refs), private)] = linked
        assert (ns, support, key, mid) == (shadow_of("n"), ev.SUPPORT_CITED, "labelled", "m3")
        assert [r[0] for r in refs] == ["e2"] and private
    else:
        assert linked == []
        _waited_for_publication(clock)
        _recorded_with_its_turn(failures)
    assert asked == [(_LABELLED, True)] * (len(clock.sleeps) + 1)


async def test_a_capture_links_a_fact_clickhouse_publishes_while_it_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse holds version 2 of the fact stored apart at version 3 for the capture's
    first two reads, then version 3. Fails when the capture records the repair at the
    first read, leaving the turns unserved until a repair pass, or reads on once the fact
    is published."""
    reads: list[Any] = []
    asked: list[Any] = []

    def published(key: Any) -> int:
        reads.append(key)
        return 3 if len(reads) > 2 else 2

    linked, clock = _clickhouse_at(monkeypatch, published, asked)
    assert await _capture(monkeypatch, {"labelled": "m3"}) == []
    assert [(ns, row[2], private) for ns, row, private in linked] == [(shadow_of("n"), "m3", True)]
    assert clock.sleeps == [0.05, 0.1]
    assert asked == [(_LABELLED, True)] * 3


@pytest.mark.parametrize(("interval_ms", "lane_pass"), [(0, 0.05), (20, 0.05), (2000, 2.0)])
async def test_a_capture_waits_two_lane_passes_at_any_publish_interval(
    monkeypatch: pytest.MonkeyPatch, interval_ms: int, lane_pass: float
) -> None:
    """The capture waits DUE_AFTER_S and two lane passes as the lanes pace them: at
    LOOM_PG_PUBLISH_INTERVAL_MS, but never closer than `pg_lanes.MIN_PAUSE_S`, and reads
    four times at most. Fails when a setting under that floor ends the wait before two
    real passes, or when a long pass sends more reads."""
    from server.settings import settings

    monkeypatch.setattr(settings, "pg_publish_interval_ms", interval_ms)
    asked: list[Any] = []
    linked, clock = _clickhouse_at(monkeypatch, 2, asked)
    failures = await _capture(monkeypatch, {"labelled": "m3"})
    assert linked == []
    _waited_for_publication(clock, lane_pass)
    assert asked == [(_LABELLED, True)] * 4
    _recorded_with_its_turn(failures)


async def test_with_delivery_off_a_capture_records_the_fact_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With LOOM_PG_DELIVERY_ENABLED off no lane publishes the fact stored apart. Fails
    when the capture waits for it anyway, or links it while ClickHouse holds version 2."""
    from server.settings import settings

    monkeypatch.setattr(settings, "pg_delivery_enabled", False)
    asked: list[Any] = []
    linked, clock = _clickhouse_at(monkeypatch, 2, asked)
    failures = await _capture(monkeypatch, {"labelled": "m3"})
    assert (linked, clock.sleeps, asked) == ([], [], [(_LABELLED, True)])
    _recorded_with_its_turn(failures)


@pytest.mark.parametrize("late", [2, None], ids=["behind", "no_row"])
async def test_a_capture_links_the_fact_clickhouse_holds_and_records_the_one_it_does_not(
    monkeypatch: pytest.MonkeyPatch, late: int | None
) -> None:
    """Two facts stored apart at version 3 in one capture: ClickHouse holds `labelled` at
    version 3, and `late` at version 2 or not at all, since a kept version can share its
    id with a version at another identity. Fails when the capture links both, records
    both, links neither, asks again about the fact it linked, or treats a key ClickHouse
    holds no row for as published."""
    from server.memory.app import projection_failures as pf

    late_key = ("o", shadow_of("n"), "a", "u1", "s1", "late")
    asked: list[Any] = []
    rows = {"m3": ("labelled", 3, 7), "m4": ("late", 3, 7)}

    def published(key: Any) -> int | None:
        return late if key == late_key else 3

    linked, clock = _clickhouse_at(monkeypatch, published, asked, rows)
    failures = await _capture(monkeypatch, {"labelled": "m3", "late": "m4"})
    assert [(ns, row[1], row[2]) for ns, row, _ in linked] == [(shadow_of("n"), "labelled", "m3")]
    [failure] = failures
    assert (failure["projection"], failure["memory_keys"], failure["payload"]["memory_ids"]) == (
        pf.BELIEF_SOURCES_APART,
        ["late"],
        ["m4"],
    )
    assert list(failure["payload"]["links"]) == ["m4"]
    _waited_for_publication(clock)
    assert sorted(key for key, _ in asked[:2]) == sorted([_LABELLED, late_key])
    assert asked[2:] == [(late_key, True)] * len(clock.sleeps)
    assert all(private for _, private in asked)


def _recorded_with_its_turn(failures: list[dict[str, Any]]) -> None:
    """The one repair the capture recorded of the fact stored apart: under the shadow and
    its user, with the version and label set stored and the turn it cites."""
    from server.memory.app import projection_failures as pf
    from server.memory.app.extract import evidence as ev

    [failure] = failures
    assert (failure["projection"], failure["namespace"], failure["user_id"]) == (
        pf.BELIEF_SOURCES_APART,
        shadow_of("n"),
        "u1",
    )
    assert failure["payload"]["versions"] == {
        "m3": {"version": 3, "label_set_id": 7, "reach_removed": []}
    }
    cited = failure["payload"]["links"]["m3"]
    assert cited["support_type"] == ev.SUPPORT_CITED
    assert [ref[0] for ref in cited["refs"]] == ["e2"]


async def test_a_retry_of_rows_stored_apart_links_only_the_ids_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the repair of a failed link of rows stored apart links every live row of
    their keys in the derived shadow, or any row when the failure names no id, which it
    gives up before any read (`no_rows_named`): another user's row of the same key there
    would take this call's evidence. The ids are read from the authority, before the link
    and again after it."""
    import dataclasses

    from server.memory.app import evidence
    from server.memory.app import projection_failures as pf

    class Rows:
        async def query_all(self, _sql: str, *, params: dict[str, Any]) -> list[dict[str, str]]:
            assert (params["ns"], params["keys"]) == (shadow_of("n"), ["k1"])
            return [
                {"memory_key": "k1", "memory_id": "m2"},
                {"memory_key": "k1", "memory_id": "m9"},
            ]

    asked: list[list[str]] = []

    async def heads(org: str, ns: str, ids: list[str], **kw: Any) -> dict[str, Any]:
        assert (org, ns, kw["strong"]) == ("o", shadow_of("n"), True)
        asked.append(list(ids))
        return {i: _head("k1", i, 3) for i in ids}

    async def every_head(org: str, ns: str, ids: list[str], **kw: Any) -> dict[str, Any]:
        """The recheck's read: each id's one head."""
        return {i: [head] for i, head in (await heads(org, ns, ids, **kw)).items()}

    linked: list[list[tuple[str, str]]] = []

    async def link(**kw: Any) -> None:
        linked.append(kw["memory_links"])

    monkeypatch.setattr(evidence, "link_belief_sources", link)
    monkeypatch.setattr("server.memory.store.heads_by_ids_for_write", heads)
    monkeypatch.setattr(evidence, "heads_of_ids_for_write", every_head)
    monkeypatch.setattr(evidence, "memory_rows_by_identity_keys", _none_in_the_target)
    monkeypatch.setattr(
        "server.memory.store.conflict_resolver.under_erasure", AsyncMock(return_value=False)
    )
    apart = pf.ProjectionFailureRow(
        failure_id="f1",
        org="o",
        namespace=shadow_of("n"),
        agent="a",
        projection=pf.BELIEF_SOURCES_APART,
        source_operation="memory.set_from_messages",
        source_resource_id="r",
        memory_keys=["k1"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={
            "evidence_ids": ["e1"],
            "memory_ids": ["m2"],
            "versions": {"m2": {"version": 3}},
            "user_id": "p1",
        },
    )
    no_ids = dataclasses.replace(apart, payload={"evidence_ids": ["e1"], "user_id": "p1"})
    retried = [await pf._retry(f, ch=Rows()) for f in (apart, no_ids)]
    assert [(r.resolved, r.reason) for r in retried] == [(True, ""), (False, pf.NO_ROWS_NAMED)]
    assert linked == [[("k1", "m2")]]
    assert asked == [["m2"], ["m2"]]


def _record_call(
    monkeypatch: pytest.MonkeyPatch, *, apart: bool, evidence_ids: list[str]
) -> tuple[MemorySetFromMessagesInput, list[Any], list[dict[str, Any]], list[tuple[str, str]]]:
    """A schema-mode capture of `rec1`, attributed and kept under its person, whose write
    stores it at version 2 under label set 5, `apart` or in the target, and whose turns are
    `evidence_ids`. Returns the call and, as it runs, the bulk inputs it sends, the typed
    records it projects and where it stores its turns."""
    import server.memory.app.extract.handler as mx
    from server.llm.client import LLMResult
    from server.memory.app.extract import ExtractedRecord

    projected: list[dict[str, Any]] = []
    sent: list[Any] = []
    turns: list[tuple[str, str]] = []

    async def attribute(_ctx: Any) -> Attribution:
        return Attribution(_kept("p1"), "p1")  # kept under its person

    async def evidence(input: Any, _msgs: Any, **_k: Any) -> list[str]:
        turns.append((input.namespace, input.user_id))
        return evidence_ids

    async def typed(*_a: Any, **_k: Any) -> tuple[ExtractedRecord, LLMResult]:
        return (
            ExtractedRecord(record={"amount": 4.5}),
            LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m"),
        )

    async def extracted(
        bulk: Any, *, attributed: bool
    ) -> tuple[MemoryBulkSetOutput, frozenset[str], None]:
        assert attributed
        sent.append(bulk)
        row = _BulkSetResult(memory_key="rec1", version=2, memory_id="m1", withheld=KEPT_FOR_P)
        row._stored_label = (5, ())
        return MemoryBulkSetOutput(written=[row]), frozenset({"rec1"} if apart else ()), None

    async def inline(_input: Any, record: dict[str, Any], *_a: Any, **_k: Any) -> bool:
        projected.append(record)
        return True

    monkeypatch.setattr(mx.labels, "attribution_of", attribute)
    monkeypatch.setattr(mx.labels, "record_write", AsyncMock())
    monkeypatch.setattr(mx, "_write_source_evidence", evidence)
    monkeypatch.setattr(mx, "write_extracted", extracted)
    monkeypatch.setattr(mx, "_write_inline_record_projection", inline)
    monkeypatch.setattr("server.memory.app.extract.extract_typed_record_iterative", typed)
    call = MemorySetFromMessagesInput(
        org="o",
        namespace="n",
        agent="a",
        messages=[{"role": "user", "content": TEXT}],
        memory_key="rec1",
        record_schema={"amount": "number"},
        per_item_outcome="kept",
    )
    return call, sent, projected, turns


@pytest.mark.parametrize("apart", [False, True])
async def test_a_record_stored_apart_gets_no_typed_record(
    monkeypatch: pytest.MonkeyPatch, apart: bool
) -> None:
    """`memory_records` is keyed by namespace alone, so it would serve a typed record kept
    in its person's own scope to every reader; the call says it skipped the projection.
    Fails too when the turns of an attributed call are stored beside no row stored apart,
    whose links alone reach them, or are dropped without saying so."""
    import server.memory.app.extract.handler as mx
    from server.observability import degradations

    degradations.begin()
    _stub_projections(monkeypatch)
    linked = Linked()
    call, sent, projected, turns = _record_call(monkeypatch, apart=apart, evidence_ids=[])
    monkeypatch.setattr(mx, "_link_written_memories_to_evidence", linked)
    out = await mx.handle_memory_set_from_messages(call)
    assert [b.per_item_outcome for b in sent] == ["kept"]
    assert [r.memory_key for r in out.written] == ["rec1"]
    # The turns are stored with the record stored apart, and with no other row, which would
    # not link them.
    assert turns == ([(shadow_of("n"), "p1")] if apart else [])
    if apart:
        assert projected == [] and linked.keys == [[]]
        assert linked.apart == [[("rec1", "m1", "p1", 2, (5, ()))]]
        assert any("projection_skipped" in d for d in out.degraded)
    else:
        assert projected == [{"amount": 4.5}] and linked.keys == [["rec1"]]
        assert linked.apart == [[]]
        assert out.degraded == ["memory_evidence: projection_skipped (no fact stored apart)"]


@pytest.mark.parametrize("published", [1, 2], ids=["clickhouse_behind", "clickhouse_holds_it"])
async def test_a_record_stored_apart_is_linked_once_clickhouse_holds_its_version(
    monkeypatch: pytest.MonkeyPatch, published: int
) -> None:
    """The schema-mode path of a capture under the Postgres authority: the record kept
    under its person is stored apart at version 2, its write alone answering at its commit.
    Fails when the capture links it while ClickHouse still holds version 1, by which the
    readers judge the link, records no repair for it, or reads ClickHouse or links outside
    private work; once ClickHouse holds version 2 the capture links it itself."""
    import server.memory.app.extract.handler as mx
    from server.memory.app import projection_failures as pf
    from server.memory.app.extract import evidence as ev
    from server.observability import degradations

    degradations.begin()
    _stub_projections(monkeypatch)
    asked: list[Any] = []
    linked, clock = _clickhouse_at(monkeypatch, published, asked, {"m1": ("rec1", 2, 5)})
    failures: list[dict[str, Any]] = []

    async def record(_input: Any, **kw: Any) -> None:
        failures.append(kw)

    call, _, _, _ = _record_call(monkeypatch, apart=True, evidence_ids=["e1"])
    monkeypatch.setattr(
        mx, "_link_written_memories_to_evidence", ev._link_written_memories_to_evidence
    )
    monkeypatch.setattr(ev, "record_input_projection_failure", record)
    await mx.handle_memory_set_from_messages(call)
    if published == 2:
        assert failures == []
        assert linked == [(shadow_of("n"), ["extracted_from", "rec1", "m1", [("e1", 0, 0)]], True)]
    else:
        assert linked == []
        [failure] = failures
        assert (failure["projection"], failure["user_id"], failure["payload"]["memory_ids"]) == (
            pf.BELIEF_SOURCES_APART,
            "p1",
            ["m1"],
        )
        assert failure["payload"]["links"] == {
            "m1": {"support_type": "extracted_from", "refs": [["e1", 0, 0]]}
        }
    key = ("o", shadow_of("n"), "a", "p1", call.session_id, "rec1")
    assert asked == [(key, True)] * (len(clock.sleeps) + 1)
    if published == 1:
        _waited_for_publication(clock)
    else:
        assert clock.sleeps == []


async def test_an_attributed_call_that_extracts_nothing_says_it_stored_no_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an attributed call that stores no fact apart, here a record request under
    LOOM_LLM_PROVIDER=none, stores its turns, which no fact links, so no read serves them
    and no person erasure finds them, or drops them without naming the projection it
    skipped."""
    import server.memory.app.extract.handler as mx
    from server.observability import degradations
    from server.settings import settings

    degradations.begin()
    _stub_projections(monkeypatch)
    turns: list[Any] = []

    async def attribute(_ctx: Any) -> Attribution:
        return Attribution(_kept("p1"), "p1")

    async def evidence(input: Any, _msgs: Any, **_k: Any) -> list[str]:
        turns.append(input)
        return ["e1"]

    monkeypatch.setattr(settings, "llm_provider", "none")
    monkeypatch.setattr(mx.labels, "attribution_of", attribute)
    monkeypatch.setattr(mx.labels, "record_write", AsyncMock())
    monkeypatch.setattr(mx, "_write_source_evidence", evidence)
    out = await mx.handle_memory_set_from_messages(
        MemorySetFromMessagesInput(
            org="o",
            namespace="n",
            agent="a",
            messages=[{"role": "user", "content": TEXT}],
            memory_key="rec1",
            record_schema={"amount": "number"},
            per_item_outcome="kept",
        )
    )
    assert turns == [] and out.evidence_ids == [] and out.written == []
    assert "memory_evidence: projection_skipped (no fact stored apart)" in out.degraded


@pytest.mark.parametrize("attributed", [False, True])
async def test_the_turns_of_an_attributed_call_are_stored_where_its_facts_are(
    monkeypatch: pytest.MonkeyPatch, attributed: bool
) -> None:
    """Fails when the turns of a call per-item reads attribute are stored in the target,
    where every reader of the namespace reads its evidence rows and chunks, or under the
    request's user rather than the one its facts are kept for, which that user's erasure
    would not find; when their chunks carry no label, or are stored before their label set,
    which no read of the shadow serves without; or when an unattributed call's turns move."""
    from server.memory.app import labels
    from server.memory.app.extract import handler

    stored: list[tuple[str, str, LabelSet]] = []

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        stored.append((org, target, label))

    monkeypatch.setattr(labels, "record_write", record_write)
    request = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", session_id="s1", messages=[{"content": TEXT}]
    )
    kept = _kept("p1")
    label = kept if attributed else LabelSet((), (), "person", "person")
    turns = await handler._turns(request, Attribution(label, "p1" if attributed else "-"))
    if attributed:
        where = (turns.input.namespace, turns.input.user_id, turns.input.session_id)
        assert where == (shadow_of("n"), "p1", "s1")
        assert turns.label == {"label_set_id": kept.label_set_id, "reach_removed": []}
        assert turns.apart and not turns.held and stored == [("o", "n", kept)]
    else:
        assert turns.input is request and turns.label is None
        assert not turns.apart and stored == []


async def test_the_turns_of_an_attributed_call_are_held_while_a_replica_cannot_erase_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call per-item reads attribute stores its turns in the derived shadow
    while a live replica runs a build whose session or person erasure does not reach them
    there: that erasure would leave them behind and pass its census. Fails too when the
    call stores them in the target instead, for every reader of it, records a label set for
    them, or does not say it skipped them."""
    from server.memory.app import labels
    from server.memory.app.extract import handler
    from server.observability import degradations

    async def older(migration: int) -> bool:
        return migration != label_scope.CAPTURE_TURNS_MIGRATION

    record_write = AsyncMock()
    evidence_write = AsyncMock(return_value=["e1"])
    monkeypatch.setattr(instances, "fleet_at_cached", older)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(handler, "_source_evidence_ids", evidence_write)
    degradations.begin()
    request = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", session_id="s1", messages=[{"content": TEXT}]
    )
    turns = await handler._turns(request, Attribution(_kept("p1"), "p1"))
    assert turns.held and turns.apart and turns.label is None
    evidence = handler._EvidenceWrite.start(turns, [{"role": "user", "content": TEXT}], None)
    assert await evidence.ids(fact_stored_apart=True) == []
    evidence_write.assert_not_called()
    record_write.assert_not_called()
    assert degradations.current() == [
        "memory_evidence: projection_skipped (a live replica is older)"
    ]


async def test_the_chunks_of_turns_stored_apart_carry_their_label_and_name_a_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the raw-turn chunks of an attributed call are stored in the target, or in
    the shadow with no label, either of which serves them to readers the items' lists leave
    out; when they name no fact stored apart as their parent, so the erasure of those facts
    leaves them; when a failed chunk write is recorded as `memory_chunks`, which an older
    build replays with no label, under the call's own identity, which the kept user's
    erasure does not find, or without the call's evidence ids, so the retry would chunk the
    other turns the shadow holds of the session; or when turns stored beside no fact, which
    nothing links, are chunked."""
    from server.memory.app import projection_failures as pf
    from server.memory.app.extract import handler

    chunks: list[tuple[Any, list[str], Any, Any]] = []
    failures: list[tuple[Any, dict[str, Any]]] = []

    async def write_chunks(
        input: Any, _msgs: Any, *, parent_memory_keys: list[str], evidence_ids: Any, label: Any
    ) -> None:
        chunks.append((input, parent_memory_keys, evidence_ids, label))
        raise RuntimeError("insert failed")

    async def record(input: Any, **kw: Any) -> None:
        failures.append((input, kw))

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(handler, "write_memory_chunks", write_chunks)
    monkeypatch.setattr(handler, "_link_written_memories_to_evidence", Linked())
    monkeypatch.setattr(handler, "_write_session_summary", nothing)
    monkeypatch.setattr(handler, "record_input_projection_failure", record)
    request = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", session_id="s1", messages=[{"content": TEXT}]
    )
    stored = request.model_copy(update={"namespace": shadow_of("n"), "user_id": "p1"})
    label = {"label_set_id": 7, "reach_removed": []}
    state = WorkflowState(
        written=[
            {"memory_key": "k1", "memory_id": "m1", "version": 1, "withheld": KEPT_FOR_P},
            {"memory_key": "k2", "memory_id": "m2", "version": 1, "withheld": KEPT_FOR_P},
        ],
        apart=frozenset({"k1", "k2"}),
        attributed=True,
    )
    turns = handler._Turns(stored, label)
    msgs = [{"role": "user", "content": TEXT}]
    await project(request, msgs, state, ["e1"], turns)
    assert chunks == [(stored, ["k1", "k2"], ["e1"], label)]
    ((where, kw),) = failures
    assert where is stored and kw["projection"] == pf.CHUNKS_APART
    assert kw["memory_keys"] == ["k1", "k2"]
    assert kw["payload"] == {
        "message_count": 1,
        "session_id": "s1",
        "label_set_id": 7,
        "reach_removed": [],
        "evidence_ids": ["e1"],
    }
    # No evidence row stored beside the facts (no fact stored apart, or a failed write):
    # no chunk, which no turn would link to them.
    chunks.clear()
    await project(request, msgs, state, [], turns)
    assert chunks == []


async def test_a_retry_of_chunks_stored_apart_writes_them_with_their_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the repair of a failed chunk write of turns stored apart writes the
    chunks with no label, which no read of the shadow serves, or a `memory_chunks`
    failure's with one."""
    import dataclasses

    from server.memory.app import projection_failures as pf

    written: list[tuple[str, str, Any]] = []

    async def write_chunks(input: Any, _msgs: Any, **kw: Any) -> None:
        written.append((input.namespace, input.user_id, kw.get("label")))

    class Turns:
        """The turns of the failed write, stored under the kept user in the shadow."""

        async def query_all(self, _sql: str, *, params: dict[str, Any]) -> list[dict[str, Any]]:
            user = "p1" if params["ns"] == shadow_of("n") else "-"
            return [{"role": "user", "content": TEXT, "user_id": user, "evidence_id": "e1"}]

    monkeypatch.setattr("server.memory.app.chunk_projection.write_memory_chunks", write_chunks)
    monkeypatch.setattr(
        "server.memory.store.conflict_resolver.under_erasure", AsyncMock(return_value=False)
    )
    apart = pf.ProjectionFailureRow(
        failure_id="f1",
        org="o",
        namespace=shadow_of("n"),
        agent="a",
        projection=pf.CHUNKS_APART,
        source_operation="memory.set_from_messages",
        source_resource_id="memory.set_from_messages:s1:-",
        memory_keys=["k1"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={
            "message_count": 1,
            "label_set_id": 7,
            "reach_removed": [],
            "user_id": "p1",
            "evidence_ids": ["e1"],
        },
    )
    own = dataclasses.replace(
        apart, namespace="n", projection="memory_chunks", payload={"message_count": 1}
    )
    retried = [await pf._retry(f, ch=Turns()) for f in (apart, own)]
    assert [r.resolved for r in retried] == [True, True]
    assert written == [
        (shadow_of("n"), "p1", {"label_set_id": 7, "reach_removed": []}),
        ("n", "-", None),
    ]


# Two captures' turns of one shared session (one agent, session and run) in the shadow of
# `n`, each kept for its person: p1's, whose chunk write failed, and p2's.
P1_TURN, P2_TURN = "00000000-0000-0000-0000-0000000000e1", "00000000-0000-0000-0000-0000000000e2"
_TWO_CAPTURES = (
    "INSERT INTO loom.memory_evidence (org, namespace, agent, user_id, session_id,"
    " source_resource_id, evidence_id, role, content) VALUES "
    + ", ".join(
        f"('o', '{shadow_of('n')}', 'a', '{user}', 's1', 'memory.set_from_messages:s1:-',"
        f" '{turn}', 'user', 'what {user} was told')"
        for user, turn in (("p1", P1_TURN), ("p2", P2_TURN))
    )
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_a_retry_of_chunks_stored_apart_chunks_the_failed_calls_turns_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the repair of a failed chunk write of turns stored apart chunks every turn
    the shadow holds of the session: another capture's turns, kept for another person, would
    be stored under the failed call's label and served to its readers, under a user neither
    person's erasure finds. A failure that names no evidence id stays active."""
    import dataclasses

    from server.memory.app import projection_failures as pf

    written: list[tuple[str, list[str], list[str]]] = []

    async def write_chunks(input: Any, msgs: list[dict[str, str]], **kw: Any) -> None:
        written.append((input.user_id, [m["content"] for m in msgs], kw["evidence_ids"]))

    monkeypatch.setattr("server.memory.app.chunk_projection.write_memory_chunks", write_chunks)
    monkeypatch.setattr(
        "server.memory.store.conflict_resolver.under_erasure", AsyncMock(return_value=False)
    )
    failure = pf.ProjectionFailureRow(
        failure_id="f1",
        org="o",
        namespace=shadow_of("n"),
        agent="a",
        projection=pf.CHUNKS_APART,
        source_operation="memory.set_from_messages",
        source_resource_id="memory.set_from_messages:s1:-",
        memory_keys=["k1"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={
            "label_set_id": 7,
            "reach_removed": [],
            "user_id": "p1",
            "evidence_ids": [P1_TURN],
        },
    )
    ch = LocalCH(ddl("memory_evidence"), _TWO_CAPTURES)
    assert (await pf._retry(failure, ch=ch)).resolved
    assert written == [("p1", ["what p1 was told"], [P1_TURN])]
    unnamed = dataclasses.replace(failure, payload={"label_set_id": 7, "user_id": "p1"})
    retried = await pf._retry(unnamed, ch=ch)
    assert not retried.resolved and retried.error and len(written) == 1


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_a_person_erasure_takes_the_turns_a_labelled_call_stored_beside_a_kept_fact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the erasure of a fact kept for its person leaves the chunk of the turn
    its call stored beside it while its census passes: the call's label is labelled, so the
    call stores its turns under the request's user '-', and the fact, which revised p1's
    kept row, is stored under p1."""
    from server.memory.app import derived_erasure, labels
    from server.memory.app.extract import handler
    from tests.unit.test_apart_turns_sql import _chunking

    shadow, fact = shadow_of("n"), "00000000-0000-0000-0000-0000000000f1"
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_versions"),
        view("memory_versions_mv"),
        ddl("memory_belief_sources"),
        ddl("memory_evidence"),
        ddl("memory_chunk_sources"),
        ddl_less_vector_codec("memory_chunks"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version) VALUES ('o', '{shadow}', 'a', 'p1', 's1', 'k1', '{fact}', 1)",
    )
    _chunking(monkeypatch, ch)
    for module in ("server.memory.app.evidence", "server.memory.app.extract.evidence"):
        monkeypatch.setattr(f"{module}.get_client", lambda: ch)
    monkeypatch.setattr(labels, "record_write", AsyncMock())
    monkeypatch.setattr(handler, "_write_session_summary", AsyncMock())
    request = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", session_id="s1", messages=[{"content": TEXT}]
    )
    labelled = LabelSet((), (), "person", "person", item_set_id=42)
    turns = await handler._turns(request, Attribution(labelled, request.user_id))
    msgs = [{"role": "user", "content": TEXT}]
    state = WorkflowState(
        written=[{"memory_key": "k1", "memory_id": fact, "version": 1, "withheld": KEPT_FOR_P}],
        apart=frozenset({"k1"}),
        attributed=True,
    )
    evidence = handler._EvidenceWrite.start(turns, msgs, None)
    evidence_ids = await evidence.ids(fact_stored_apart=True)
    await project(request, msgs, state, evidence_ids, turns)
    key = (shadow, "a", "p1", "s1", "k1")
    left = {"loom.memory_chunks": 1, "loom.memory_evidence": 1}
    assert await derived_erasure.turns_left("o", [(key, 1)]) == left
    assert await derived_erasure.purge_turns("o", [(key, 1)]) == 2
    assert await derived_erasure.turns_left("o", [(key, 1)]) == {}
    assert await ch.query_all("SELECT 1 FROM loom.memory_chunks") == []
