"""memory.chain records each row it serves under the namespace the row is stored in.

A labelled write is stored in its target's derived shadow (`naming.shadow_of`), and a read
lets in the shadow rows whose label set the caller holds. Each row a chain serves (a
node's rows, a decision end's, the decision row a version is shown on, an experiment an
assessment counts) goes to the run's record with its stored namespace and label columns,
so a shadow row adds its set whatever other namespace the chain reaches, and a write the
run makes next carries the set's entries, never landing unlabelled in the target. What
the chain reads without label columns (the seed's decision, a version's statement and
stamp) is kept in the namespace itself and records that target's removal summary. The
answer names no shadow.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_chain import MemoryChainInput, MemoryChainOutput
from server.memory.api.models_decision import DecisionRow
from server.memory.app import chain, decision_history, labels, run_reads
from server.memory.app.decision_history import ChainEnd, ChainLink, DecisionChain
from server.memory.domain.decision_versions import VersionStamp
from server.memory.domain.labels import token_run_key
from server.memory.domain.lineage import EXTRACTOR_WRITER
from server.memory.domain.record_kinds import KindHead, assesses
from server.memory.domain.upstream import Edge
from server.memory.store import KindRecord, operator_edges, reads, records, upstream_reads
from server.memory.store import run_reads as run_reads_store
from server.memory.store.operator_edges import ChainEdgeRead
from server.observability import degradations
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
E7 = "e7#2:everyone"

# The real statement, answered by a fake that trims a stored row to its SELECT list.
KIND_HEADS = reads.kind_heads
# The real facts read, which a case runs over fake history and edge reads.
FACTS = chain._facts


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
    kind: str = "",
) -> dict[str, Any]:
    agent, user_id, session_id = EXTRACTOR_WRITER if mined else ("writer", "-", "-")
    return {
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "memory_key": key,
        # No namespace in the id: the answer serves it.
        "memory_id": f"id-{key}-{label_set_id}",
        "memory_type": kind or ("decision" if key.startswith("decision:") else "note"),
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


def _ns(minutes: int) -> int:
    """The version a write `minutes` after `_AT` takes: its nanosecond."""
    return int((_AT + timedelta(minutes=minutes)).timestamp()) * 10**9


def _head(namespace: str, key: str, kind: str) -> KindHead:
    return KindHead(
        namespace=namespace,
        agent="writer",
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_id=f"id-{key}",
        memory_type=kind,
        tags=(),
        actor="w",
        created_at=_AT,
        version=1,
        sensitivity="",
        text="t",
        source_class="asserted",
    )


def _ladder_row(
    namespace: str,
    minutes: int,
    actor: str,
    sha: str,
    *,
    label_set_id: int = 0,
    removed: Sequence[str] = (),
    pinned: bool = False,
) -> dict[str, Any]:
    """A version of the row `id-note` at `NOTE` as the ladder's statement answers it, label
    columns included."""
    return {
        "namespace": namespace,
        "agent": "writer",
        "user_id": "-",
        "session_id": "-",
        "memory_key": NOTE,
        "memory_id": "id-note",
        "version": _ns(minutes),
        "status": "active",
        "sha256": sha,
        "actor": actor,
        "memory_type": "note",
        **dict.fromkeys(("tombstoned_at", "invalid_at", "expires_at", "valid_to")),
        **dict.fromkeys(("verified_at", "confirmed_at", "redacted_at", "lock_until")),
        **dict.fromkeys(("on_expire", "superseded_by", "duplicate_of", "verified_by"), ""),
        **dict.fromkeys(("verified_sha256", "redaction_reason", "lock_mode", "moved"), ""),
        "pinned": pinned,
        "correction": False,
        "aside": False,
        "event": False,
        "label_set_id": label_set_id,
        "reach_removed": list(removed),
        "input_namespaces": [],
    }


class _LadderCH:
    """`loom.memory_versions` holding `rows`, read by a reader under `scope`: the ladder's
    statement answers the newest `per` versions of each identity under each name at the
    keys it asks for, newest first by key, each with whether `scope` admits it, and the
    oldest-version read the oldest version of each row `scope` admits, with its label
    columns. `sent` holds each statement it answered, in order."""

    def __init__(self, rows: Iterable[dict[str, Any]], scope: LabelScope) -> None:
        self.rows = list(rows)
        self.scope = scope
        self.sent: list[str] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.sent.append(sql)
        params = params or {}
        keys = set(params.get("keys", ()))
        held = sorted(
            (r for r in self.rows if r["memory_key"] in keys),
            key=lambda r: (r["memory_key"], -r["version"]),
        )
        if "min(version)" in sql:
            # Newest first, so the last admitted version of each row is its oldest.
            oldest = {
                (r["namespace"], r["memory_id"]): r
                for r in held
                if label_scope.admits(r, self.scope)
            }
            return [
                {
                    "namespace": r["namespace"],
                    "memory_id": r["memory_id"],
                    "oldest": r["version"],
                    "oldest_set": r["label_set_id"],
                    "oldest_removed": r["reach_removed"],
                }
                for r in oldest.values()
            ]
        listed: Counter[tuple[str, ...]] = Counter()
        out = []
        for r in held:
            name = (r["namespace"], r["agent"], r["user_id"], r["session_id"], r["memory_key"])
            listed[name] += 1
            if listed[name] <= params["per"]:
                readable = label_scope.admits(r, self.scope, table="loom.memory_versions")
                out.append(r | {"readable": readable})
        return out


def _real_ladder(
    monkeypatch: pytest.MonkeyPatch, rows: Iterable[dict[str, Any]], scope: LabelScope
) -> _LadderCH:
    """The chain's real ladder over `rows`, judged under `scope`, the request's label scope
    of every namespace it reads; and the client that answers its statements."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    client = _LadderCH(rows, scope)  # answers the ladder's statements
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(upstream_reads, "_default_client", lambda: client)
    monkeypatch.setattr(chain, "ladder_versions_by_name", upstream_reads.ladder_versions_by_name)
    return client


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
            return chain._Facts({}, set(), {}, [])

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


def _input(key: str = SEED) -> MemoryChainInput:
    return MemoryChainInput(org=ORG, namespace=TEAM, memory_key=key)


def _noted_keys(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The key of each row the chain notes with its label columns, as it notes them."""
    keys: list[str] = []
    note = chain._note_rows

    def noting(heads: Iterable[KindHead]) -> None:
        heads = list(heads)
        keys.extend(h.memory_key for h in heads)
        note(heads)

    monkeypatch.setattr(chain, "_note_rows", noting)
    return keys


def _real_facts(monkeypatch: pytest.MonkeyPatch, evidence: dict[str, list[Edge]]) -> None:
    """The chain's facts as `chain._facts` reads them, over a history that holds no
    version, state or writer statement unless a case reads a real ladder (`_real_ladder`),
    and the evidence edges of each namespace."""

    async def ladder(
        org: str, namespace: str, keys: Sequence[str], **_: Any
    ) -> upstream_reads.NamedLadder:
        return upstream_reads.NamedLadder({k: [] for k in keys}, set(), {}, {})

    async def states(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def evidence_into(org: str, namespace: str, keys: Sequence[str]) -> list[Edge]:
        return [e for e in evidence.get(namespace, []) if e.to_key in keys]

    async def history(*_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(chain, "_facts", FACTS)
    monkeypatch.setattr(chain, "ladder_versions_by_name", ladder)
    monkeypatch.setattr(chain, "version_states", states)
    monkeypatch.setattr(operator_edges, "evidence_into", evidence_into)
    monkeypatch.setattr(chain, "kind_record_history", history)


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
async def test_the_seed_decision_records_its_target_s_removals(
    monkeypatch: pytest.MonkeyPatch, found: bool
) -> None:
    """Fails when the seed's decision, read over statements that keep no label columns for
    the chain (its record and its writer's row), is served with nothing noted of the
    namespace those are kept in, the target, whose removal summary holds every removal they
    carry; when it falls back on every set the request reads in the shadow, where neither is
    ever stored; or when a seed whose decision is not served falls back at all."""
    _walked().install(monkeypatch)
    record = DecisionRow(memory_key=SEED, namespace=TEAM, outcome="Use the table")

    async def seed_decision(org: str, namespace: str, key: str) -> DecisionRow | None:
        return record if found else None

    monkeypatch.setattr(chain, "seed_decision", seed_decision)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input())
    assert out.seed_decision == (record if found else None)
    assert served.fallback_targets == ({TEAM} if found else set())
    assert served.fallback_shadows == set()
    assert served.label_sets == {(SHADOW, 41)}


async def test_a_kept_version_at_the_seed_records_its_own_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's kept version of the seed's key sits in the derived shadow under that
    person's `user_id`, beside the shared decision: the seed's node serves it as a row of
    its own, noted with its set, while the decision record the seed serves is the one kept
    in the target. Fails when the kept row is noted without its set, or when the seed's
    decision falls back on the shadow because a kept row stands at its key."""
    _Chain(
        [
            _stored(TEAM, SEED, "Use the table", mined=True, removed=["e1#4:everyone"]),
            {
                **_stored(SHADOW, SEED, "Use the queue for my exports", label_set_id=9),
                "user_id": "ana",
            },
        ],
        [],
    ).install(monkeypatch)
    record = DecisionRow(memory_key=SEED, namespace=TEAM, outcome="Use the table")

    async def seed_decision(org: str, namespace: str, key: str) -> DecisionRow:
        return record

    monkeypatch.setattr(chain, "seed_decision", seed_decision)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input())
    (seed,) = out.nodes
    assert sorted(r.excerpt for r in seed.rows) == ["Use the queue for my exports", "Use the table"]
    assert out.seed_decision == record
    assert served.label_sets == {(SHADOW, 9)}
    assert served.removals == {"e1#4"}
    assert served.fallback_targets == {TEAM} and served.fallback_shadows == set()
    assert "~derived" not in out.model_dump_json()


@pytest.mark.parametrize(
    ("title", "stamped", "falls_back"),
    [("Use cron", True, True), ("", True, True), ("", False, False)],
    ids=["statement and stamp served", "stamp alone served", "neither served"],
)
async def test_a_version_end_notes_its_decision_row_and_falls_back_for_its_statement(
    monkeypatch: pytest.MonkeyPatch, title: str, stamped: bool, falls_back: bool
) -> None:
    """Fails when a version of another namespace's decision is shown without its decision
    row noted with its label columns, or when its statement or stamp, read without label
    columns from the closed record kept beside that row, is served with nothing noted of
    the row's namespace, whose removal summary holds the record's removals. A stamp served
    with no statement (a key `high` in any version, an anonymized version, a refused
    statement) falls back too; a version that serves neither falls back on nothing."""
    stamp = VersionStamp("v1", _AT, _AT) if stamped else None
    decided = DecisionChain(
        [ChainEnd(COMPANY, SEED, "v1", 1, "why", title, "derived", stamp)],
        [ChainLink((TEAM, SEED, ""), (COMPANY, SEED, "v1"), "revises", _AT)],
        False,
    )
    _Chain(
        [
            _stored(TEAM, SEED, "Use the table", mined=True),
            _stored(COMPANY, SEED, "Use the stream", mined=True, removed=["e2#3:everyone"]),
        ],
        [],
        decided,
    ).install(monkeypatch)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input())
    assert [(n.namespace, n.version_id) for n in out.nodes] == [("", ""), (COMPANY, "v1")]
    assert served.label_sets == set() and served.removals == {"e2#3"}
    assert served.namespaces == {TEAM, COMPANY}
    assert served.fallback_targets == ({COMPANY} if falls_back else set())
    assert served.fallback_shadows == set()


async def test_an_assessment_notes_each_experiment_row_it_counts_with_its_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an assessment of a hypothesis served from an experiment row does not
    note that row where the node is built: the answer says the experiment is done and what
    it found. An experiment row that does not count for the hypothesis (it carries a
    removal the hypothesis does not) adds no assessment and is not noted."""
    hyp = "hyp:queue"
    _Chain(
        [
            _stored(TEAM, hyp, "Exports back up the queue", kind="hypothesis", removed=[E7]),
            _stored(TEAM, "exp:load", "Load test", kind="experiment", removed=[E7]),
            _stored(TEAM, "exp:soak", "Soak test", kind="experiment", removed=["e9#1:everyone"]),
        ],
        [],
    ).install(monkeypatch)
    edges = [Edge(k, hyp, "supports", _AT, declared=_AT) for k in ("exp:load", "exp:soak")]
    _real_facts(monkeypatch, {TEAM: edges})
    noted = _noted_keys(monkeypatch)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input(hyp))
    (node,) = out.nodes
    assert [a.memory_key for r in node.rows for a in r.assessments] == ["exp:load"]
    assert sorted(noted) == ["exp:load", hyp]
    assert served.removals == {"e7#2"} and served.namespaces == {TEAM}


@pytest.mark.parametrize("walked", [False, True], ids=["assessed", "a-node-too"])
async def test_an_experiment_under_the_shadow_counts_for_no_hypothesis_of_the_target(
    monkeypatch: pytest.MonkeyPatch, walked: bool
) -> None:
    """A hypothesis row of the target counts the experiments its status counts, and the
    status read (`kind_status`) reads the target alone. Fails when an experiment stored
    under a label set counts for it, which the row's readers who lack that set cannot read
    and the stored status never counts. That experiment is noted only when the answer
    serves it elsewhere, as a node of the walk."""
    hyp = "hyp:queue"
    _Chain(
        [
            _stored(TEAM, hyp, "Exports back up the queue", kind="hypothesis"),
            _stored(SHADOW, "exp:load", "Load test", kind="experiment", label_set_id=41),
        ],
        [(hyp, "exp:load", "related_to")] if walked else [],
    ).install(monkeypatch)
    _real_facts(monkeypatch, {TEAM: [Edge("exp:load", hyp, "supports", _AT, declared=_AT)]})
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input(hyp))
    assert [n.memory_key for n in out.nodes] == ([hyp, "exp:load"] if walked else [hyp])
    assert [a for r in out.nodes[0].rows for a in r.assessments] == []
    assert served.label_sets == ({(SHADOW, 41)} if walked else set())


async def test_an_experiment_counts_for_a_row_every_reader_of_it_can_read() -> None:
    """An experiment of the target counts for a row of the target and for one under a set;
    one under a set counts only for a row under that same set."""
    row = _head(TEAM, "hyp:queue", "hypothesis")
    labelled = replace(row, namespace=SHADOW, label_set_id=41)
    exps = [
        _head(TEAM, "exp:load", "experiment"),
        replace(_head(SHADOW, "exp:load", "experiment"), label_set_id=41),
        replace(_head(SHADOW, "exp:load", "experiment"), label_set_id=42),
    ]
    assert [assesses(x, row) for x in exps] == [True, False, False]
    assert [assesses(x, labelled) for x in exps] == [True, True, False]


@pytest.mark.parametrize("kept_newer", [False, True], ids=["shared-served", "kept-served"])
async def test_a_kept_version_and_the_shared_one_show_one_row_with_its_own_facts(
    monkeypatch: pytest.MonkeyPatch, kept_newer: bool
) -> None:
    """A person's kept version under the shadow keeps the shared one's `memory_id`. The
    node shows the one the reader is served, the newer, and reads its writer from that
    row's own versions, noting its label alone. Fails when the other row is shown, or its
    label noted, or its versions name the shown row's writer: the shared row restated the
    kept one's claim, which the kept row's writer did not write there. A kept row whose id
    holds an older shared version names no writer, since its claim may have started
    there."""
    note = NOTE
    shared = {
        **_stored(TEAM, note, "Shared text", removed=["e5#1:everyone"]),
        "memory_id": "id-note",
        "version": _ns(30) if not kept_newer else _ns(0),
    }
    kept = {
        **_stored(SHADOW, note, "Kept text", label_set_id=9, removed=["e5#1:everyone"]),
        "memory_id": "id-note",
        "version": _ns(10),
    }
    # The read answers the row that is not served last.
    _Chain([shared, kept] if not kept_newer else [kept, shared], []).install(monkeypatch)
    ladder = [
        _ladder_row(TEAM, 0, "ana", "a"),
        _ladder_row(SHADOW, 10, "bo", "k", label_set_id=9),
        *([_ladder_row(TEAM, 30, "carol", "k")] if not kept_newer else []),
    ]
    _real_facts(monkeypatch, {})
    _real_ladder(monkeypatch, ladder, LabelScope(targets=(TEAM,), shadows={SHADOW: (9,)}))
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input(note))
    ((row,),) = [n.rows for n in out.nodes]
    if kept_newer:
        assert (row.excerpt, row.written_by) == ("Kept text", "")
        assert served.label_sets == {(SHADOW, 9)}
    else:
        assert (row.excerpt, row.written_by) == ("Shared text", "carol")
        assert served.label_sets == set()
    assert served.removals == {"e5#1"}


async def test_a_key_with_more_rows_than_a_node_shows_notes_the_shown_rows_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A node shows at most `ROWS_SHOWN` rows of its key, its mined decision among them, and
    serves nothing of the others. Fails when a row the node does not show is noted, which
    records a set no served row carries."""
    newer = [
        {
            **_stored(SHADOW, SEED, f"Note {n}", label_set_id=n),
            "agent": f"writer-{n}",
            "created_at": _AT + timedelta(hours=n),
        }
        for n in range(1, chain.ROWS_SHOWN + 1)
    ]
    _Chain([_stored(TEAM, SEED, "Use the table", mined=True), *newer], []).install(monkeypatch)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input())
    (seed,) = out.nodes
    # The mined row takes the place of the oldest of the newer rows.
    shown = [f"Note {n}" for n in range(chain.ROWS_SHOWN, 1, -1)]
    assert [r.excerpt for r in seed.rows] == [*shown, "Use the table"]
    assert served.label_sets == {(SHADOW, n) for n in range(2, chain.ROWS_SHOWN + 1)}


def _leg_with_an_assessment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A decision leg from the team's mined decision to the company's decision and one of
    its versions. The company's key holds a hypothesis row under set 5 of its shadow, which
    an experiment under the same set supports."""
    stamp = VersionStamp("v1", _AT, _AT)
    decided = DecisionChain(
        [
            ChainEnd(COMPANY, SEED, "", 1, "why", "Use the stream", "derived"),
            ChainEnd(COMPANY, SEED, "v1", 2, "why", "Use cron", "derived", stamp),
        ],
        [],
        False,
    )
    company_shadow = f"{COMPANY}~derived"
    _Chain(
        [
            _stored(TEAM, SEED, "Use the table", mined=True),
            _stored(COMPANY, SEED, "Use the stream", mined=True, removed=["e2#3:everyone"]),
            {
                **_stored(company_shadow, SEED, "Streams back up", kind="hypothesis"),
                "agent": "writer-2",
                "memory_id": "id-hypothesis",
                "label_set_id": 5,
            },
            _stored(company_shadow, "exp:load", "Load", kind="experiment", label_set_id=5),
        ],
        [],
        decided,
    ).install(monkeypatch)
    _real_facts(monkeypatch, {COMPANY: [Edge("exp:load", SEED, "supports", _AT, declared=_AT)]})


async def test_a_leg_notes_the_experiment_rows_its_assessments_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the decision leg serves an assessment of a decision end's hypothesis row
    without noting the experiment row it counts. That row's set is the hypothesis row's,
    which is noted too, so the case watches the rows noted."""
    _leg_with_an_assessment(monkeypatch)
    noted = _noted_keys(monkeypatch)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input())
    (end,) = [n for n in out.nodes if n.namespace == COMPANY and not n.version_id]
    assert [a.memory_key for r in end.rows for a in r.assessments] == ["exp:load"]
    assert "exp:load" in noted
    assert (f"{COMPANY}~derived", 5) in served.label_sets
    assert served.removals == {"e2#3"}


async def test_a_leg_that_fails_after_its_reads_notes_none_of_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decision leg reads a decision end's rows in another namespace and an experiment
    one of their assessments counts, then fails building a version's node: the chain serves
    the walk alone (`_read_leg`). Fails when the leg noted a row, or that experiment, before
    every node was built, so the record keeps rows the answer never served."""
    _leg_with_an_assessment(monkeypatch)

    def unbuilt(*_: Any) -> Any:
        raise RuntimeError("version row not built")

    monkeypatch.setattr(chain, "_version_row", unbuilt)
    with degradations.scoped(), request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input())
        noted = degradations.current()
    assert any("decision_links_unread" in n for n in noted), noted
    assert [(n.memory_key, n.namespace) for n in out.nodes] == [(SEED, "")]
    assert served.namespaces == {TEAM}
    assert served.label_sets == set() and served.removals == set()
    assert served.fallback_targets == set() and served.fallback_shadows == set()


async def test_a_kept_version_the_reader_cannot_read_changes_nothing_of_the_shared_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader holds a set of the shadow but not a person's kept set. That person's newer
    kept version, stored under the shared row's identity, is hidden from the reader, who is
    served the shared row. Fails when the hidden version cuts the identity's list under
    both names, so the shared row shows no writer and loses its pin: a row the reader
    cannot read changes their answer. The row reads as it does without the kept version."""
    shared = {**_stored(TEAM, NOTE, "Shared text"), "memory_id": "id-note", "version": _ns(20)}
    reader = LabelScope(targets=(TEAM,), shadows={SHADOW: (41,)})
    history = [_ladder_row(TEAM, 0, "ana", "a"), _ladder_row(TEAM, 20, "carol", "c", pinned=True)]
    kept = _ladder_row(SHADOW, 30, "bo", "k", label_set_id=9)
    rows = []
    for ladder in (history, [*history, kept]):
        _Chain([shared], []).install(monkeypatch)
        _real_facts(monkeypatch, {})
        _real_ladder(monkeypatch, ladder, reader)
        out = await chain.handle_memory_chain(_input(NOTE))
        ((row,),) = [n.rows for n in out.nodes]
        rows.append(row)
    alone, beside = rows
    assert (alone.written_by, alone.written_at) == ("carol", _AT + timedelta(minutes=20))
    assert beside == alone


async def test_a_hidden_version_in_a_row_s_own_history_cuts_it_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ladder ends a row's list above a version the reader cannot read, and the row
    reads as cut there (`chain._cut_rows`). Fails when the row names the writer of its
    newest version, which restated the hidden one's claim: that claim's writer is one the
    reader may not be told."""
    shared = {**_stored(TEAM, NOTE, "Shared text"), "memory_id": "id-note", "version": _ns(20)}
    reader = LabelScope(targets=(TEAM,), unheld={TEAM: (E7,)})
    ladder = [
        _ladder_row(TEAM, 0, "ana", "a"),
        _ladder_row(TEAM, 10, "bo", "b", removed=[E7]),
        _ladder_row(TEAM, 20, "carol", "b"),
    ]
    _Chain([shared], []).install(monkeypatch)
    _real_facts(monkeypatch, {})
    _real_ladder(monkeypatch, ladder, reader)
    out = await chain.handle_memory_chain(_input(NOTE))
    ((row,),) = [n.rows for n in out.nodes]
    assert (row.written_by, row.written_at) == ("", None)


async def test_a_stated_status_notes_the_record_it_is_served_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer's record carries the removals its writer's row carried when it was written,
    such as a kept version's then, which the row the reader is served may not. Fails when
    the status it states is served on the row and the record is not noted with its label
    columns: the record then misses a removal the answer drew on."""
    hyp = "hyp:queue"
    _Chain([_stored(TEAM, hyp, "Exports back up the queue", kind="hypothesis")], []).install(
        monkeypatch
    )
    _real_facts(monkeypatch, {})
    said = {"stated_status": "supported", "stated_at": _AT.isoformat(), "stated_by": "ana"}
    record = KindRecord(
        hyp,
        ("writer", "-", "-"),
        "r-1",
        json.dumps(said),
        _AT,
        namespace=TEAM,
        reach_removed=("e8#1:everyone",),
    )

    async def history(*_: Any) -> list[KindRecord]:
        return [record]

    monkeypatch.setattr(chain, "kind_record_history", history)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input(hyp))
    (node,) = out.nodes
    assert [(a.source, a.outcome) for r in node.rows for a in r.assessments] == [
        ("writer", "supported")
    ]
    assert served.removals == {"e8#1"} and served.namespaces == {TEAM}


async def test_the_record_history_reads_each_record_s_label_columns() -> None:
    """Fails when `kind_record_history` reads a record without the name, set and removals
    it is stored with, which the chain notes when it serves what the record states."""
    stored = {
        "memory_key": "hyp:queue",
        "identity_agent": "writer",
        "user_id": "-",
        "session_id": "-",
        "rid": "r-1",
        "record_json": "{}",
        "created_at": _AT,
        "state": "active",
        "valid_at": None,
        "valid_to": None,
        "version": 1,
        "source_class": "asserted",
        "namespace": SHADOW,
        "label_set_id": 41,
        "reach_removed": ["e8#1:everyone"],
    }

    class _RecordsCH:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            return [_selected(sql, stored)]

    client: Any = _RecordsCH()  # answers the history's statement
    (record,) = await records.kind_record_history(
        ORG, TEAM, "hypothesis", [("hyp:queue", "writer", "-", "-")], ch=client
    )
    assert (record.namespace, record.label_set_id, record.reach_removed) == (
        SHADOW,
        41,
        ("e8#1:everyone",),
    )


@pytest.mark.parametrize("hidden", [False, True], ids=["alone", "beside-a-hidden-revision"])
async def test_a_kept_row_reads_as_cut_whatever_the_shared_row_s_list_hides(
    monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """A person is served their kept version, which revised the shared row they read. A
    later revision of the shared row carries a removal the person lacks. Fails when that
    hidden revision ends the shared row's list before its older version, so the kept row
    no longer reads as starting after it and names its own first writer: the answer then
    hangs on a version the person cannot read. Both read as cut, naming no writer."""
    kept = {
        **_stored(SHADOW, NOTE, "Kept text", label_set_id=9),
        "memory_id": "id-note",
        "version": _ns(10),
    }
    person = LabelScope(targets=(TEAM,), shadows={SHADOW: (9,)}, unheld={TEAM: (E7,)})
    ladder = [
        _ladder_row(TEAM, 0, "ana", "a"),
        _ladder_row(SHADOW, 10, "bo", "k", label_set_id=9),
        *([_ladder_row(TEAM, 30, "carol", "c", removed=[E7])] if hidden else []),
    ]
    _Chain([kept], []).install(monkeypatch)
    _real_facts(monkeypatch, {})
    _real_ladder(monkeypatch, ladder, person)
    out = await chain.handle_memory_chain(_input(NOTE))
    ((row,),) = [n.rows for n in out.nodes]
    assert (row.excerpt, row.written_by, row.written_at) == ("Kept text", "", None)


async def test_a_kept_version_s_redaction_moves_no_time_of_the_shared_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redaction moves the event time of every later version of its own list. Fails when
    the kept version's redaction moves the shared row's later version, so the person who
    reads the kept version is told a later time for the shared row than everyone else."""
    shared = {**_stored(TEAM, NOTE, "Shared text"), "memory_id": "id-note", "version": _ns(30)}
    kept = {
        **_stored(SHADOW, NOTE, "Kept text", label_set_id=9),
        "memory_id": "id-note",
        "version": _ns(10),
    }
    redacted = {
        **_ladder_row(SHADOW, 10, "bo", "k", label_set_id=9),
        "redacted_at": _AT + timedelta(hours=1),
    }
    ladder = [_ladder_row(TEAM, 0, "ana", "a"), redacted, _ladder_row(TEAM, 30, "carol", "c")]
    _Chain([shared, kept], []).install(monkeypatch)
    _real_facts(monkeypatch, {})
    _real_ladder(monkeypatch, ladder, LabelScope(targets=(TEAM,), shadows={SHADOW: (9,)}))
    out = await chain.handle_memory_chain(_input(NOTE))
    ((row,),) = [n.rows for n in out.nodes]
    assert (row.excerpt, row.written_by) == ("Shared text", "carol")
    assert row.written_at == _AT + timedelta(minutes=30)


async def test_the_versions_a_row_s_facts_are_read_from_are_noted_with_their_sets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person shared their kept row, which dropped the kept entry, so the row's set is
    not its older version's. The row names that version's writer. Fails when the record
    notes the row's set alone and not the set of each version its facts are read from."""
    row = {**_stored(SHADOW, NOTE, "Shared now", label_set_id=41), "version": _ns(20)}
    ladder = [
        {**_ladder_row(SHADOW, 10, "bo", "k", label_set_id=9), "memory_id": row["memory_id"]},
        {**_ladder_row(SHADOW, 20, "ana", "k", label_set_id=41), "memory_id": row["memory_id"]},
    ]
    _Chain([row], []).install(monkeypatch)
    _real_facts(monkeypatch, {})
    _real_ladder(monkeypatch, ladder, LabelScope(targets=(TEAM,), shadows={SHADOW: (9, 41)}))
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input(NOTE))
    ((shown,),) = [n.rows for n in out.nodes]
    assert shown.written_by == "bo"
    assert served.label_sets == {(SHADOW, 9), (SHADOW, 41)}


@pytest.mark.parametrize("readable", [False, True], ids=["hidden", "one-readable"])
async def test_a_row_reads_as_cut_by_an_older_version_of_its_id_the_reader_can_read(
    monkeypatch: pytest.MonkeyPatch, readable: bool
) -> None:
    """The derived shadow holds more versions of the shared row's id than the ladder's
    statement reads of that list, each older than the shared row. Fails when the shared
    row reads as cut while the reader can read none of them, or when the ladder sends
    other statements than it does without them: how many versions the reader cannot read
    sit there then changes the answer or its statement count. One the reader can read,
    past the statement's limit, cuts it, since the row's claim may have started there."""
    monkeypatch.setattr(upstream_reads, "LADDER_VERSIONS", 1)
    shared = {**_stored(TEAM, NOTE, "Shared text"), "memory_id": "id-note", "version": _ns(20)}
    reader = LabelScope(targets=(TEAM,), shadows={SHADOW: (41,)})
    history = [_ladder_row(TEAM, 20, "carol", "c")]
    kept = [_ladder_row(SHADOW, m, "bo", "k", label_set_id=9) for m in (5, 10)]
    older = [_ladder_row(SHADOW, 0, "ana", "a", label_set_id=41)] if readable else []
    rows, sent = [], []
    for ladder in (history, [*history, *kept, *older]):
        _Chain([shared], []).install(monkeypatch)
        _real_facts(monkeypatch, {})
        client = _real_ladder(monkeypatch, ladder, reader)
        out = await chain.handle_memory_chain(_input(NOTE))
        ((row,),) = [n.rows for n in out.nodes]
        rows.append(row)
        sent.append(client.sent)
    alone, beside = rows
    assert (alone.written_by, alone.written_at) == ("carol", _AT + timedelta(minutes=20))
    if readable:
        assert (beside.written_by, beside.written_at) == ("", None)
    else:
        assert beside == alone
        assert sent[0] == sent[1]


@pytest.mark.parametrize(
    ("name", "label_set_id", "older", "noted"),
    [
        (
            SHADOW,
            9,
            _ladder_row(TEAM, 0, "ana", "a", removed=["e5#1:everyone"]),
            ({(SHADOW, 9)}, {"e5#1"}),
        ),
        (TEAM, 0, _ladder_row(SHADOW, 0, "ana", "a", label_set_id=41), ({(SHADOW, 41)}, set())),
    ],
    ids=["kept-cut-by-the-shared-row", "shared-cut-by-a-shadow-version"],
)
async def test_the_version_that_cuts_a_shown_row_is_noted_with_its_label(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    label_set_id: int,
    older: dict[str, Any],
    noted: tuple[set[tuple[str, int]], set[str]],
) -> None:
    """A shown row reads as cut because its id holds an older version the reader can read
    under the other name, which no node shows. Fails when the record misses that version's
    set or removals: the answer, a row that names no writer, drew on it."""
    row = {
        **_stored(name, NOTE, "Text", label_set_id=label_set_id),
        "memory_id": "id-note",
        "version": _ns(10),
    }
    reader = LabelScope(targets=(TEAM,), shadows={SHADOW: (9, 41)})
    ladder = [older, _ladder_row(name, 10, "bo", "k", label_set_id=label_set_id)]
    _Chain([row], []).install(monkeypatch)
    _real_facts(monkeypatch, {})
    _real_ladder(monkeypatch, ladder, reader)
    with request_work.collect_served() as served:
        out = await chain.handle_memory_chain(_input(NOTE))
    ((shown,),) = [n.rows for n in out.nodes]
    assert (shown.written_by, shown.written_at) == ("", None)
    assert (served.label_sets, served.removals) == noted
