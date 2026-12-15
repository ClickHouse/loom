"""`entity.decide` and `entity.history` on a store held in memory: a commit's four
steps in order, each fatal, and a retry after its rows landed; a capped gather; the
preview counts the slice cuts or that fail, null and named in `preview_incomplete`; the
values a revoked `not_entity` stops serving as current; and the history of a name whose
identity cannot be read: as written with no cursor on a first page, 503 on a
continuation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import namespace_write_marks
from server.core.ch import sequential_reads_active
from server.core.errors import BackendUnavailableError, PreconditionFailedError
from server.identity.app import namespace_ontology
from server.memory.api.models_entity import (
    EntityDecideInput,
    EntityDecideOutput,
    EntityHistoryInput,
    EntityHistoryOutput,
)
from server.memory.app import entity_decide, entity_history, graph_support, graph_write_marks
from server.memory.app import identity as identity_app
from server.memory.app.identity import EntityIdentity
from server.memory.domain.entity_identity import PERSON_KINDS, Facts, MapRow, clusters, decisions
from server.memory.store import entity_identity as store
from server.observability import audit, degradations

ORG, NS = "acme", "home"
_STEPS = ["audit", "key", "mark", "rows"]


class _Store:
    """The decision rows inserted so far, the commit steps taken, and the reads a test
    slows (`slow`) or fails (`failing`, a commit step or a read)."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.steps: list[str] = []
        self.failing = ""
        self.slow: set[str] = set()
        self.capped = False
        # Whether each decision read ran with sequential consistency.
        self.read_modes: list[bool] = []

    async def _step(self, name: str) -> None:
        self.steps.append(name)
        if self.failing == name:
            raise RuntimeError(f"{name} failed")

    async def _read(self, name: str) -> None:
        if name in self.slow:
            await asyncio.sleep(10)
        if self.failing == name:
            raise RuntimeError(f"{name} failed")

    def made(self) -> list[store.DecisionRow]:
        """Each decision row as its newest version reads."""
        newest: dict[tuple[str, str], dict[str, Any]] = {}
        for row in self.rows:
            key = (row["decision_id"], row["name"])
            if key not in newest or row["version"] > newest[key]["version"]:
                newest[key] = row
        return [entity_decide._as_read(r) for r in newest.values()]

    async def decisions_naming(
        self,
        ch: Any,
        *,
        org: str,
        namespace: str,
        names: Any,
        include_revoked: bool = False,
        kinds: Any = PERSON_KINDS,
        detail: bool = False,
    ) -> list[store.DecisionRow]:
        self.read_modes.append(sequential_reads_active())
        return [
            r
            for r in self.made()
            if r.name in names and r.kind in kinds and (include_revoked or r.revoked_at is None)
        ]

    async def resolve_stored(
        self, org: str, namespace: str, names: Any, **_: Any
    ) -> EntityIdentity:
        in_force = [r.decision() for r in self.made() if r.revoked_at is None]
        # The asked names and every name a decision in force names: what the gather reaches.
        gathered = list(dict.fromkeys([*names, *(n for d in in_force for n in d.names())]))
        facts = Facts(
            forward={n: MapRow(n, n) for n in gathered},
            decisions=decisions(in_force),
            capped=self.capped,
        )
        return EntityIdentity(
            org, namespace, facts=facts, by_name=clusters(facts, gathered), sequential=True
        )

    async def decision_by_id(
        self, ch: Any, *, org: str, namespace: str, decision_id: str
    ) -> store.DecisionRow | None:
        return next((r for r in self.made() if r.decision_id == decision_id), None)

    def decide(self, decision_id: str, kind: str, entity: str, other: str, day: int) -> None:
        """Hold a decision in force, made on `day` of January."""
        self.rows += store.decision_rows(
            org=ORG,
            namespace=NS,
            decision_id=decision_id,
            kind=kind,
            entity=entity,
            other=other,
            actor="ana",
            source_class="asserted",
            decided_at=datetime(2026, 1, day, tzinfo=UTC),
            version=1,
        )


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Store]:
    held = _Store()

    async def step(name: str, *_: Any, **__: Any) -> None:
        await held._step(name)

    async def insert(ch: Any, rows: list[dict[str, Any]]) -> None:
        await held._step("rows")
        held.rows += rows

    async def read(name: str, answer: Any) -> Any:
        await held._read(name)
        return answer

    async def types(*_: Any) -> dict[str, str]:
        return await read("types", {})

    async def hidden_among(*_: Any, op: str, strict: bool = False, **__: Any) -> frozenset[str]:
        """Hides nothing; a failed read raises under `strict`, else hides nothing and
        notes it, as `identity_app.hidden_among` does."""
        try:
            return await read("hidden", frozenset())
        except RuntimeError as e:
            if strict:
                raise identity_app.IdentityUnavailable("RuntimeError") from e
            degradations.partial(op, "identity_unavailable", e)
            return frozenset()

    monkeypatch.setattr(entity_decide, "get_client", object)
    monkeypatch.setattr(entity_history, "get_client", object)
    monkeypatch.setattr(identity_app, "resolve_stored", held.resolve_stored)
    monkeypatch.setattr(store, "decisions_naming", held.decisions_naming)
    monkeypatch.setattr(store, "decision_by_id", held.decision_by_id)
    monkeypatch.setattr(audit, "emit_strict", lambda *a, **k: step("audit"))
    monkeypatch.setattr(namespace_write_marks, "land_identity_key", lambda *a, **k: step("key"))
    monkeypatch.setattr(graph_write_marks, "record_write_now", lambda *a, **k: step("mark"))
    monkeypatch.setattr(store, "insert_decision_rows", insert)
    monkeypatch.setattr(store, "link_counts", lambda *a, **k: read("link_counts", {}))
    monkeypatch.setattr(store, "subject_facts", lambda *a, **k: read("subject_facts", []))
    monkeypatch.setattr(store, "pair_residue_heads", lambda *a, **k: read("residue", []))
    monkeypatch.setattr(graph_support, "applies", lambda *a: read("support", True))
    monkeypatch.setattr(
        namespace_ontology, "load_relation_cardinality", lambda *a: read("cardinality", {})
    )
    monkeypatch.setattr(identity_app, "hidden_among", hidden_among)
    monkeypatch.setattr(entity_decide, "read_cluster_types", types)
    return held


def _decide(**fields: Any) -> EntityDecideOutput:
    sent = {
        "org": ORG,
        "namespace": NS,
        "decision": "same",
        "entity": "billing-svc",
        "other": "payments-ledger",
        **fields,
    }
    return asyncio.run(entity_decide.handle_entity_decide(EntityDecideInput(**sent)))


@pytest.mark.parametrize("failing", _STEPS)
def test_a_commit_stops_at_its_first_failed_step_and_writes_no_row(
    held: _Store, failing: str
) -> None:
    held.failing = failing
    with pytest.raises(BackendUnavailableError) as refused:
        _decide(dry_run=False, reason="the service was renamed")
    assert held.steps == _STEPS[: _STEPS.index(failing) + 1]
    assert held.rows == []
    # Once the audit row is written, the caller cannot tell whether the decision landed.
    assert refused.value.extra["outcome_unknown"] is (failing != "audit")


def test_a_commit_writes_in_order_and_a_retry_answers_the_decision_in_force(
    held: _Store,
) -> None:
    made = _decide(dry_run=False, reason="the service was renamed")
    assert made.applied and held.steps == _STEPS
    assert {r["name"] for r in held.rows} == {"billing-svc", "payments-ledger"}
    held.steps.clear()
    again = _decide(dry_run=False, reason="the service was renamed")
    assert (again.applied, again.decision_id, held.steps) == (False, made.decision_id, [])
    assert again.decision is not None and again.decision.decision_id == made.decision_id


@pytest.mark.parametrize("kind", ["same", "different"])
def test_a_capped_gather_refuses_a_decision_that_walks_clusters(held: _Store, kind: str) -> None:
    held.capped = True
    with pytest.raises(PreconditionFailedError) as refused:
        _decide(decision=kind)
    assert refused.value.extra["reason"] == "cluster_too_large"
    assert "identity_capped" in _decide(decision="not_entity", other="").warnings


def test_a_preview_count_the_slice_cuts_is_null_and_named_never_zero(held: _Store) -> None:
    held.slow.add("subject_facts")
    answer = _decide()
    assert answer.preview_incomplete == ["facts_no_longer_current"]
    assert answer.facts_no_longer_current_total is None
    assert answer.facts_no_longer_current == []
    assert answer.facts_by_name is not None and answer.type_conflict is None


def test_a_type_read_that_fails_is_named_incomplete_not_read_as_types_that_agree(
    held: _Store, caplog: pytest.LogCaptureFixture
) -> None:
    held.failing = "types"
    with degradations.scoped() as noted, caplog.at_level(logging.WARNING):
        answer = _decide()
    assert answer.type_conflict is None and answer.preview_incomplete == ["type_conflict"]
    assert "type_conflict" not in answer.warnings
    assert [str(n).split(" (")[0] for n in noted] == ["entity.decide: type_conflict_unread"]
    assert "preview count type_conflict unread (RuntimeError)" in caplog.text


def test_an_unread_far_side_names_the_count_incomplete(
    monkeypatch: pytest.MonkeyPatch, held: _Store
) -> None:
    """`globex`, a value of `billing-svc`, is a name the gather did not reach, so its
    hidden state is read apart, strictly. Fails when that read fails and the count
    answers as if it hid nothing."""

    async def subject_facts(*_: Any, **__: Any) -> list[Any]:
        return [("billing-svc", "work_at", "globex", datetime(2026, 2, 1, tzinfo=UTC))]

    monkeypatch.setattr(store, "subject_facts", subject_facts)
    held.failing = "hidden"
    with degradations.scoped() as noted:
        answer = _decide()
    assert answer.preview_incomplete == ["facts_no_longer_current"]
    assert answer.facts_no_longer_current_total is None
    assert [str(n).split(" (")[0] for n in noted] == [
        "entity.decide: facts_no_longer_current_unread"
    ]


# Decision ids are UUIDs: a cursor position carries one.
_HIDES, _JOINS, _OLD, _MID, _NEW = (f"00000000-0000-4000-8000-00000000000{i}" for i in range(5))


@pytest.mark.parametrize(
    ("hidden_seen", "listed"),
    [(1, []), (3, [("joanna", "work_at", "globex", "acme")])],
    ids=["hidden_value_older", "hidden_value_newer"],
)
def test_a_revoked_not_entity_lists_only_values_that_were_current(
    monkeypatch: pytest.MonkeyPatch, held: _Store, hidden_seen: int, listed: list[Any]
) -> None:
    """`jo`, hidden by a `not_entity`, shares a cluster with `joanna`. Revoking the
    `not_entity` serves `jo`'s value again: it never was current, so it never stops
    being current; `joanna`'s value, current while `jo` was hidden, stops when `jo`'s
    is newer. Fails when the preview lists a value no read served before."""
    held.decide(_JOINS, "same", "jo", "joanna", 1)
    held.decide(_HIDES, "not_entity", "jo", "", 2)
    relations = [
        ("jo", "work_at", "acme", datetime(2026, 2, hidden_seen, tzinfo=UTC)),
        ("joanna", "work_at", "globex", datetime(2026, 2, 2, tzinfo=UTC)),
    ]

    async def subject_facts(*_: Any, **__: Any) -> list[Any]:
        return relations

    monkeypatch.setattr(store, "subject_facts", subject_facts)
    answer = _decide(decision="revoke", entity="", other="", decision_id=_HIDES)
    assert answer.preview_incomplete == []
    assert [
        (f.subject, f.relation, f.losing_value, f.winning_value)
        for f in answer.facts_no_longer_current
    ] == listed
    assert answer.facts_no_longer_current_total == len(listed)


def _history(**fields: Any) -> EntityHistoryOutput:
    sent = {"org": ORG, "namespace": NS, **fields}
    return asyncio.run(entity_history.handle_entity_history(EntityHistoryInput(**sent)))


@pytest.fixture
def unread_identity(monkeypatch: pytest.MonkeyPatch, held: _Store) -> None:
    """The real gather, whose map read outlasts its slice, and the namespace's identity
    key in the read-your-writes window."""

    async def slow_map(*_: Any, **__: Any) -> dict[str, MapRow]:
        await asyncio.sleep(10)
        return {}

    async def nothing(*_: Any, **__: Any) -> Any:
        return {}

    async def members(*_: Any, **__: Any) -> tuple[dict[str, list[str]], set[str]]:
        return {}, set()

    async def in_window(*_: Any, **__: Any) -> bool:
        return True

    async def no_types(*_: Any, **__: Any) -> dict[str, str]:
        return {}

    monkeypatch.undo()
    monkeypatch.setattr(entity_history, "get_client", object)
    monkeypatch.setattr(store, "decisions_naming", held.decisions_naming)
    monkeypatch.setattr(store, "map_rows", slow_map)
    monkeypatch.setattr(store, "members_of", members)
    monkeypatch.setattr(store, "degree", nothing)
    monkeypatch.setattr(identity_app, "_keys_read", lambda *a: None)
    monkeypatch.setattr(identity_app, "decisions_in_window", in_window)
    monkeypatch.setattr(entity_history, "cluster_types", no_types)


def test_a_name_whose_identity_cannot_be_read_answers_as_written_with_its_decisions(
    held: _Store, unread_identity: None
) -> None:
    held.rows = store.decision_rows(
        org=ORG,
        namespace=NS,
        decision_id="d-1",
        kind="different",
        entity="billing-svc",
        other="payments-ledger",
        actor="ana",
        source_class="asserted",
        decided_at=datetime(2026, 1, 1, tzinfo=UTC),
        version=1,
    )
    with degradations.scoped() as noted:
        out = _history(entity="billing-svc")
    assert out.entity is not None
    assert (out.entity.display_name, out.entity.known) == ("billing-svc", None)
    assert (out.entity.members, out.entity.members_total) == (None, None)
    assert [d.decision_id for d in out.decisions] == ["d-1"]
    assert out.automatic_joins is None and out.upgrade_separated == []
    assert any("identity_unavailable" in str(n) for n in noted)
    # Read after the key landed in the window: the decisions read sequentially.
    assert held.read_modes[-2:] == [True, True]


def test_a_prefix_match_lists_no_members_when_identity_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, held: _Store, unread_identity: None
) -> None:
    async def names(*_: Any, kind: str, **__: Any) -> list[str]:
        return ["todo"] if kind == "w" else []

    monkeypatch.setattr(store, "prefix_names", names)
    out = _history(prefix="todo", only="matches")
    assert out.matches is not None
    assert [(m.name, m.members, m.members_total) for m in out.matches] == [("todo", None, None)]


def _readable(monkeypatch: pytest.MonkeyPatch, held: _Store, **fields: Any) -> EntityHistoryOutput:
    """`_history` with the identity read from `held`."""
    with monkeypatch.context() as healthy:
        healthy.setattr(identity_app, "resolve_stored", held.resolve_stored)
        return _history(**fields)


def test_a_continuation_whose_identity_cannot_be_read_answers_503_and_resumes_on_retry(
    monkeypatch: pytest.MonkeyPatch, held: _Store, unread_identity: None
) -> None:
    """A first page of the cluster of `billing-svc` (joined to `payments-ledger`) shows
    its newest decision. Each continuation that cannot read the identity answers 503
    and lists nothing; the same cursor, once the identity reads, lists the decision
    naming only `payments-ledger`. Fails when a continuation answers 200 with the name
    as written."""
    held.decide(_OLD, "same", "billing-svc", "payments-ledger", 1)
    held.decide(_MID, "different", "payments-ledger", "ledger-v2", 2)
    held.decide(_NEW, "different", "billing-svc", "billing-old", 3)
    first = _readable(monkeypatch, held, entity="billing-svc", limit=1)
    assert [d.decision_id for d in first.decisions] == [_NEW]
    for _ in range(2):
        with pytest.raises(BackendUnavailableError) as refused:
            _history(entity="billing-svc", limit=1, cursor=first.next_cursor)
        assert refused.value.extra["reason"] == "identity_unavailable"
        assert refused.value.extra["retry_after_s"] == 1
    resumed = _readable(monkeypatch, held, entity="billing-svc", limit=1, cursor=first.next_cursor)
    assert [d.decision_id for d in resumed.decisions] == [_MID]


def test_a_page_whose_identity_cannot_be_read_answers_no_cursor(
    monkeypatch: pytest.MonkeyPatch, held: _Store, unread_identity: None
) -> None:
    """`payments-ledger`, joined to `billing-svc`, has a decision newer than every one
    of `billing-svc`. A page that cannot read the identity lists `billing-svc`'s newest
    and no cursor, so the next call lists the newer one. Fails when that page answers a
    cursor at `billing-svc`'s decision, which the cluster's list resumes after."""
    held.decide(_OLD, "same", "billing-svc", "payments-ledger", 1)
    held.decide(_MID, "different", "billing-svc", "billing-old", 2)
    held.decide(_NEW, "different", "payments-ledger", "ledger-v2", 3)
    degraded = _history(entity="billing-svc", limit=1)
    assert [d.decision_id for d in degraded.decisions] == [_MID]
    assert degraded.next_cursor is None
    readable = _readable(
        monkeypatch, held, entity="billing-svc", limit=1, cursor=degraded.next_cursor
    )
    assert [d.decision_id for d in readable.decisions] == [_NEW]
