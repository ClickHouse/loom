"""memory.chain records each row it serves under the namespace the row is stored in.

A labelled write is stored in its target's derived shadow (`naming.shadow_of`), and a read
lets in the shadow rows whose label set the caller holds. Each row a chain serves (a
node's rows, a decision end's, the decision row a version is shown on, an experiment an
assessment counts) goes to the run's record with its stored namespace and label columns,
so a shadow row adds its set whatever other namespace the chain reaches, and a write the
run makes next carries the set's entries, never landing unlabelled in the target. A leg
whose label columns the chain does not read (the seed's decision record, a version's
statement) records what any row of its namespace or shadow could carry. The answer names
no shadow.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import request_work
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_chain import MemoryChainInput, MemoryChainOutput
from server.memory.api.models_decision import DecisionRow
from server.memory.app import chain, decision_history, labels, run_reads
from server.memory.app.decision_history import ChainEnd, ChainLink, DecisionChain
from server.memory.domain.decision_versions import VersionStamp
from server.memory.domain.labels import token_run_key
from server.memory.domain.lineage import EXTRACTOR_WRITER
from server.memory.domain.record_kinds import KindHead
from server.memory.domain.upstream import Edge
from server.memory.store import operator_edges, reads
from server.memory.store import run_reads as run_reads_store
from server.memory.store.operator_edges import ChainEdgeRead
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.test_label_for_write import LABEL_READS, STABLE, World
from tests.unit.test_label_for_write import world as world  # the fixture
from tests.unit.test_run_reads_record import _CH, ORG, SETS, _bot, _recorded, recording_store

pytestmark = pytest.mark.asyncio

TEAM, COMPANY = "team", "company"
SHADOW = "team~derived"
SEED, NOTE = "decision:queue", "note:queue"
CHAIN = OPERATIONS_BY_NAME["memory.chain"]
_AT = datetime(2026, 12, 14, tzinfo=UTC)

# The real statement, answered by a fake that trims a stored row to its SELECT list.
KIND_HEADS = reads.kind_heads


def _selected(sql: str, row: dict[str, Any]) -> dict[str, Any]:
    """`row` as ClickHouse answers `sql`: the columns its SELECT list names, each by its
    alias where it has one."""
    listed = sql.split("SELECT", 1)[1].split("FROM ", 1)[0]
    names = {part.split()[-1] for part in listed.split(",") if part.split()}
    return {k: v for k, v in row.items() if k in names}


class _MemoryCH:
    """`loom.memory` holding `rows`, every column stored: a read answers those at the keys
    it asks for."""

    def __init__(self, rows: Iterable[dict[str, Any]]) -> None:
        self.rows = list(rows)

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        keys = set((params or {}).get("keys", ()))
        return [_selected(sql, r) for r in self.rows if r["memory_key"] in keys]


def _stored(
    namespace: str,
    key: str,
    text: str,
    *,
    label_set_id: int = 0,
    removed: Sequence[str] = (),
    mined: bool = False,
) -> dict[str, Any]:
    agent, user_id, session_id = EXTRACTOR_WRITER if mined else ("writer", "-", "-")
    return {
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "memory_key": key,
        # No namespace in the id: the answer serves it.
        "memory_id": f"id-{key}-{label_set_id}",
        "memory_type": "decision" if key.startswith("decision:") else "note",
        "tags": [],
        "actor": "w",
        "created_at": _AT,
        "version": 1,
        "sensitivity": "",
        "head_value": json.dumps(text),
        "reach_removed": list(removed),
        "source_class": "asserted",
        "namespace": namespace,
        "input_namespaces": [],
        "label_set_id": label_set_id,
    }


class _Chain:
    """A chain over `stored` rows: a request's kind heads read of a namespace answers its
    rows and its shadow's, as the label condition of a reader holding each set lets in;
    `edges` are the memory edges and `decided` what the decision links answer."""

    def __init__(
        self,
        stored: Iterable[dict[str, Any]],
        edges: Iterable[tuple[str, str, str]],
        decided: DecisionChain = decision_history.NO_CHAIN,
    ) -> None:
        self.stored = list(stored)
        self.edges = [Edge(a, b, r, _AT) for a, b, r in edges]
        self.decided = decided

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def kind_heads(org: str, namespace: str, keys: Sequence[str], **kw: Any) -> Any:
            held = [r for r in self.stored if r["namespace"] in (namespace, f"{namespace}~derived")]
            client: Any = _MemoryCH(held)  # answers the kind heads statement
            return await KIND_HEADS(org, namespace, keys, ch=client, **kw)

        async def chain_edges(
            org: str, namespace: str, keys: Sequence[str], **_: Any
        ) -> ChainEdgeRead:
            return ChainEdgeRead([("from", e) for e in self.edges if e.from_key in keys], False)

        async def chain_ends(org: str, starts: Any, **_: Any) -> DecisionChain:
            return self.decided

        async def facts(*_: Any) -> chain._Facts:
            return chain._Facts({}, set(), {})

        async def nothing(*_: Any) -> list[Any]:
            return []

        async def no_decision(*_: Any) -> None:
            return None

        monkeypatch.setattr(chain, "request_scope", lambda: WHOLE_NAMESPACE)
        monkeypatch.setattr(chain, "kind_heads", kind_heads)
        monkeypatch.setattr(operator_edges, "chain_edges", chain_edges)
        monkeypatch.setattr(decision_history, "chain_ends", chain_ends)
        monkeypatch.setattr(chain, "_facts", facts)
        monkeypatch.setattr(chain, "_suggested", nothing)
        monkeypatch.setattr(chain, "seed_decision", no_decision)


def _input() -> MemoryChainInput:
    return MemoryChainInput(org=ORG, namespace=TEAM, memory_key=SEED)


# The seed, a mined decision of the team that revises the company's, rests on a note the
# derived shadow holds under set 41.
_REVISES = DecisionChain(
    [ChainEnd(COMPANY, SEED, "", 1, "why", "Use the stream", "derived")],
    [ChainLink((TEAM, SEED, ""), (COMPANY, SEED, ""), "revises", _AT)],
    False,
)


def _walked() -> _Chain:
    return _Chain(
        [
            _stored(TEAM, SEED, "Use the table", mined=True, removed=["e1#4:everyone"]),
            _stored(SHADOW, NOTE, "The queue backs payroll exports", label_set_id=41),
            _stored(COMPANY, SEED, "Use the stream", mined=True),
        ],
        [(SEED, NOTE, "depends_on")],
        _REVISES,
    )


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, world: World) -> Iterator[_CH]:
    """A recording store over the label state `world` answers: each read's rows are what
    the run's record inserted."""
    yield from recording_store(monkeypatch)


async def test_a_write_after_a_chain_through_a_shadow_row_and_another_namespace_carries_its_set(
    store: _CH, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bot's run reads, through memory.chain, a note stored in the shadow under a set
    whose entry names `hr`, and the chain's decision leg reaches a decision of `company`;
    its next memory.set into `team` carries `hr`, and so is stored in the shadow. Fails
    when the chain records the company alone as a row it served: the reply then falls back
    on nothing in the team's shadow, the write's label names no `hr` and it lands
    unlabelled in `team`, readable by every reader of `team`."""
    SETS[SHADOW] = ((41, ("hr#0",)),)
    _walked().install(monkeypatch)
    auth = _bot()
    with request_work.collect_served() as served:
        # What the request's label scope admits in the shadow, as its loader notes it.
        request_work.note_admitted({SHADOW: (41,)}, {})
        rec = await run_reads.recording(CHAIN, auth, ORG, _input(), TEAM)
        assert rec is not None
        answer: MemoryChainOutput = await chain.handle_memory_chain(_input())
    assert [(n.memory_key, n.namespace) for n in answer.nodes] == [
        (SEED, ""),
        (SEED, COMPANY),
        (NOTE, ""),
    ]
    await run_reads.record_reply(rec, CHAIN, TEAM, served, answer)
    assert _recorded(store) == [(COMPANY, 0), ("e1", 4), ("hr", 0), (TEAM, 0)]

    # The write reads back what the run recorded.
    p = run_reads.principal(auth)
    assert p is not None
    store.levels[token_run_key(p, "")] = store.rows()
    monkeypatch.setattr(run_reads, "label_reads", LABEL_READS)
    monkeypatch.setattr(run_reads, "_reads", lambda: run_reads_store)
    ctx = labels.WriteContext(ORG, TEAM, STABLE, auth, p, "")  # type: ignore[arg-type]
    label = await labels.label_for_write(ctx, labels.Declared((), "", None))
    assert label.entries == ("company#0", "e1#4", "hr#0")


async def test_each_served_row_is_noted_under_its_stored_namespace_and_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a node's row is noted under the namespace asked without its label
    columns, or not at all: a shadow row then records no set, and a target row none of its
    removals. The answer still names no shadow: a node of the request's namespace names
    none, a shadow row's included."""
    _walked().install(monkeypatch)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input())
    assert served.label_sets == {(SHADOW, 41)}
    assert served.removals == {"e1#4"}
    assert served.namespaces == {TEAM, COMPANY}
    assert served.fallback_shadows == set() and served.fallback_targets == set()
    assert "~derived" not in out.model_dump_json()


async def test_kind_heads_keep_the_namespace_and_label_set_each_row_is_stored_under() -> None:
    """Fails when a row read from the derived shadow is named by the namespace asked, or
    loses its label set: a read that serves it would record it as a target row."""
    client: Any = _MemoryCH(
        [
            _stored(SHADOW, NOTE, "In the shadow", label_set_id=41),
            {**_stored(TEAM, NOTE, "In the team", removed=["e1#4:everyone"]), "agent": "a2"},
        ]
    )
    heads = await KIND_HEADS(ORG, TEAM, [NOTE], scope=WHOLE_NAMESPACE, ch=client)
    assert sorted((h.namespace, h.label_set_id, h.reach_removed) for h in heads) == [
        (TEAM, 0, ("e1#4:everyone",)),
        (SHADOW, 41, ()),
    ]


@pytest.mark.parametrize("found", [True, False], ids=["decision served", "no decision"])
async def test_the_seed_decision_records_what_any_row_of_the_shadow_could_carry(
    monkeypatch: pytest.MonkeyPatch, found: bool
) -> None:
    """Fails when the seed's decision, read over statements that keep no label columns for
    the chain (its record, its writer's head, its sources), is served with nothing noted of
    the shadow, where its record may sit under a set no node row carries; or when a seed
    whose decision is not served falls back at all."""
    _walked().install(monkeypatch)
    record = DecisionRow(memory_key=SEED, namespace=TEAM, outcome="Use the table")

    async def seed_decision(org: str, namespace: str, key: str) -> DecisionRow | None:
        return record if found else None

    monkeypatch.setattr(chain, "seed_decision", seed_decision)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input())
    assert out.seed_decision == (record if found else None)
    assert served.fallback_shadows == ({SHADOW} if found else set())
    assert served.label_sets == {(SHADOW, 41)}


@pytest.mark.parametrize("stated", [True, False], ids=["statement served", "none served"])
async def test_a_version_end_notes_its_decision_row_and_falls_back_for_its_statement(
    monkeypatch: pytest.MonkeyPatch, stated: bool
) -> None:
    """Fails when a version of another namespace's decision is shown without its decision
    row noted with its label columns, or when its statement or stamp, read without label
    columns, is served with nothing noted of that namespace's shadow: a version said
    before a declassification keeps the wider label the row no longer carries. A version
    that serves neither falls back on nothing."""
    stamp = VersionStamp("v1", _AT, _AT) if stated else None
    decided = DecisionChain(
        [ChainEnd(COMPANY, SEED, "v1", 1, "why", "Use cron" if stated else "", "derived", stamp)],
        [ChainLink((TEAM, SEED, ""), (COMPANY, SEED, "v1"), "revises", _AT)],
        False,
    )
    _Chain(
        [
            _stored(TEAM, SEED, "Use the table", mined=True),
            _stored(f"{COMPANY}~derived", SEED, "Use the stream", mined=True, label_set_id=7),
        ],
        [],
        decided,
    ).install(monkeypatch)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input())
    assert [(n.namespace, n.version_id) for n in out.nodes] == [("", ""), (COMPANY, "v1")]
    assert served.label_sets == {(f"{COMPANY}~derived", 7)}
    assert served.fallback_shadows == ({f"{COMPANY}~derived"} if stated else set())
    assert "~derived" not in out.model_dump_json()


def _kind_head(key: str, kind: str, namespace: str, *, set_id: int = 0, removed: Any = ()) -> Any:
    return KindHead(
        namespace=namespace,
        agent="writer",
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_id=f"id-{namespace}-{key}",
        memory_type=kind,
        tags=(),
        actor="w",
        created_at=_AT,
        version=1,
        sensitivity="",
        text=key,
        source_class="asserted",
        reach_removed=tuple(removed),
        label_set_id=set_id,
    )


async def test_an_assessment_notes_each_experiment_row_it_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an assessment of a hypothesis served from an experiment row of the
    shadow does not note that row with its set: the answer says the experiment is done
    and what it found. An experiment row that does not count for the hypothesis (it
    carries a removal the hypothesis does not) adds no assessment and is not noted."""
    hypothesis = _kind_head("hyp:queue", "hypothesis", TEAM)
    experiments = [
        _kind_head("exp:load", "experiment", SHADOW, set_id=41),
        _kind_head("exp:soak", "experiment", TEAM, removed=["e9#1:everyone"]),
    ]

    async def evidence_into(org: str, namespace: str, keys: Sequence[str]) -> list[Edge]:
        return [
            Edge(x.memory_key, hypothesis.memory_key, "supports", _AT, declared=_AT)
            for x in experiments
        ]

    async def history(*_: Any) -> list[Any]:
        return []

    async def heads(org: str, namespace: str, keys: Sequence[str], **_: Any) -> list[KindHead]:
        return [x for x in experiments if x.memory_key in keys]

    monkeypatch.setattr(operator_edges, "evidence_into", evidence_into)
    monkeypatch.setattr(chain, "kind_record_history", history)
    monkeypatch.setattr(chain, "kind_heads", heads)
    with request_work.collect_served() as served:
        found = await chain._assessments(ORG, TEAM, [hypothesis], WHOLE_NAMESPACE)
    assert [a.memory_key for a in found[hypothesis.memory_id]] == ["exp:load"]
    assert served.label_sets == {(SHADOW, 41)}
    assert served.removals == set() and served.namespaces == {TEAM}
