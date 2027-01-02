"""`upstream.still_changed`: a memory judged against a decision it declared no edge to, by
the rule a declared `depends_on` edge is judged by."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import upstream
from server.memory.domain.upstream import Change, Edge, Successor, Version
from server.memory.store import operator_edges, upstream_reads

pytestmark = pytest.mark.upstream_edges

NS = "team"
OTHER = "home"
T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
NOTE = upstream.RowRef(NS, "a", "-", "-", "setup/tests")
DECISION = upstream.RowRef(NS, "a", "-", "-", "decisions/store")
SUCCESSOR = Successor("decisions/table", "s1", "a", "-", "-", "t1")


def ver(ref: upstream.RowRef, minutes: float, sha: str, **kw: Any) -> Version:
    stamp = T0 + timedelta(minutes=minutes)
    return Version(
        memory_key=ref.memory_key,
        memory_id=kw.pop("memory_id", ref.memory_key),
        agent=ref.agent,
        user_id="-",
        session_id="-",
        version=int(stamp.timestamp() * 1e9),
        stamped_at=stamp,
        content_sha256=sha,
        actor="human:a",
        memory_type=kw.pop("memory_type", "decision"),
        namespace=ref.namespace,
        **kw,
    )


STOOD = ver(DECISION, -20, "u1")
REVISED = ver(DECISION, 5, "u2")
WRITTEN = ver(NOTE, -10, "n1")


class Store:
    """The versions two namespaces hold, and what a chain of supersessions ends in."""

    def __init__(self) -> None:
        self.versions = {NS: [WRITTEN, STOOD, REVISED], OTHER: [WRITTEN]}
        self.heads: dict[Any, tuple[str, int]] = {}
        # (name, identity) of each head the label scope leaves out
        self.hidden: set[Any] = set()
        self.texts: dict[int, str] = {}
        self.live: dict[str, Successor] = {"s1": SUCCESSOR}
        self.edges: list[Edge] = []

    async def counted_edges(self, *_: Any, **__: Any) -> list[Edge]:
        return self.edges

    async def ladder_versions(self, _org: str, namespace: str, keys: list[str], **_: Any):
        held = self.versions[namespace]
        return upstream_reads.Ladder(
            {k: [v for v in held if v.memory_key == k] for k in keys}, set(), {}
        )

    async def pg_head_versions(self, *_: Any, **__: Any):
        return upstream_reads.PgHeads(self.heads, self.hidden, {})

    async def version_rows(self, _org: str, _ns: str, refs: list[Any], **_: Any):
        class Row:
            def __init__(self, text: str) -> None:
                self.value_text = text

        return {ref: Row(self.texts.get(ref[1], f'"text {ref[1]}"')) for ref in refs}

    async def successor_chains(self, _org: str, _ns: str, ids: Any, **_: Any):
        return {i: (self.live.get(i), "human:a") for i in ids}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()
    monkeypatch.setattr(operator_edges, "counted_edges", s.counted_edges)
    monkeypatch.setattr(upstream_reads, "ladder_versions", s.ladder_versions)
    monkeypatch.setattr(upstream_reads, "pg_head_versions", s.pg_head_versions)
    monkeypatch.setattr(upstream, "version_rows", s.version_rows)
    monkeypatch.setattr(upstream, "successor_chains", s.successor_chains)
    return s


async def _still(
    row: upstream.RowRef = NOTE, *, version: int = STOOD.version
) -> upstream.Answer | None:
    ask = upstream.Ask(row, DECISION, DECISION.memory_key, version, since=STOOD.stamped_at)
    return (await upstream.still_changed("o", [ask], scope=WHOLE_NAMESPACE)).get(ask)


def _said(change: Change | None) -> tuple[str, str, Successor | None] | None:
    return change and (change.kind, change.row.content_sha256, change.successor)


def _head(**kw: Any) -> Callable[[Store], None]:
    """The decision's newest version, as `kw` says instead."""

    def write(store: Store) -> None:
        store.versions[NS][-1] = replace(ver(DECISION, 5, "u1"), **kw)

    return write


def _whitespace(store: Store) -> None:
    store.texts = {STOOD.version: '"Rows lock."', REVISED.version: '"Rows\\n lock."'}


def _taken_back(store: Store) -> None:
    store.versions[NS].append(ver(DECISION, 7, "u1"))


CASES: dict[str, tuple[Callable[[Store], None], tuple[str, str, Successor | None] | None]] = {
    "a new text": (lambda _: None, ("revised", "u2", None)),
    "whitespace only": (_whitespace, None),
    "a new text taken back": (_taken_back, None),
    "superseded": (
        _head(status="superseded", superseded_by="s1"),
        ("superseded", "u1", SUCCESSOR),
    ),
    "set aside": (_head(state="set_aside", state_cause="scope"), ("set_aside", "u1", None)),
}


@pytest.mark.parametrize("case", CASES)
async def test_an_ask_judges_as_a_declared_edge_would(store: Store, case: str) -> None:
    write, said = CASES[case]
    write(store)
    answer = await _still()
    assert answer is not None and answer.stood == WRITTEN.stamped_at
    assert _said(answer.change) == said
    store.edges = [Edge(NOTE.memory_key, DECISION.memory_key, "depends_on", STOOD.stamped_at)]
    notes = (await upstream.notes_for_rows("o", [NOTE], scope=WHOLE_NAMESPACE))[NOTE].notes
    assert [_said(c) for note in notes for c in note.changes] == ([said] if said else [])


async def test_a_supersession_without_a_live_successor_changed_nothing(store: Store) -> None:
    _head(status="superseded", superseded_by="s1")(store)
    store.live = {}
    answer = await _still()
    assert answer is not None and answer.change is None


@pytest.mark.parametrize("lost", ["redacted", "never held"])
async def test_a_text_the_history_no_longer_holds_changed_nothing(store: Store, lost: str) -> None:
    """Fails when an erased text's neighbours are compared in its place, and a mark names
    what the erasure took."""
    if lost == "redacted":
        store.versions[NS][1] = replace(STOOD, redacted_at=T0)
    answer = await _still(version=STOOD.version if lost == "redacted" else 1)
    assert answer is not None and answer.change is None


@pytest.mark.parametrize(
    "row",
    [
        {"tombstoned_at": T0},
        {"state": "set_aside", "state_cause": "scope"},
        {"state": "refuted", "state_cause": "exp:run"},
        {"event": True},
    ],
    ids=lambda row: next(iter(row.values())) if "state" in row else next(iter(row)),
)
async def test_a_row_that_stands_behind_nothing_is_not_answered(
    store: Store, row: dict[str, Any]
) -> None:
    store.versions[NS][0] = replace(WRITTEN, **row)
    assert await _still() is None


@pytest.mark.parametrize("behind", [NOTE, DECISION], ids=["the row", "the decision"])
async def test_a_history_behind_its_head_is_not_answered(
    store: Store, behind: upstream.RowRef
) -> None:
    store.heads = {(behind.namespace, behind[1:]): (behind.memory_key, REVISED.version + 1)}
    assert await _still() is None


@pytest.mark.parametrize("hidden", [NOTE, DECISION], ids=["the row", "the decision"])
async def test_a_history_the_reader_may_not_read_is_not_answered(
    store: Store, hidden: upstream.RowRef
) -> None:
    """Fails when a mark says what a decision hidden from its reader was about: the list of
    replaced decisions is one for every reader of the namespace."""
    store.hidden = {(hidden.namespace, hidden[1:])}
    assert await _still() is None


async def test_a_confirmation_moves_when_the_row_last_stood(store: Store) -> None:
    confirmed = T0 + timedelta(minutes=9)
    store.versions[NS].append(replace(ver(NOTE, 9, "n1"), confirmed_at=confirmed))
    answer = await _still()
    assert answer is not None and answer.stood >= confirmed


async def test_a_redaction_of_an_older_version_moves_no_time(store: Store) -> None:
    """Fails when it hides the change, or makes the row stand behind what it says since the
    redaction, or since the redacted text."""
    redacted = T0 + timedelta(minutes=60)
    store.versions[NS] = [
        ver(NOTE, -30, "n0", redacted_at=redacted),
        WRITTEN,
        ver(DECISION, -40, "u0", redacted_at=redacted),
        STOOD,
        REVISED,
    ]
    answer = await _still()
    assert answer is not None and answer.stood == WRITTEN.stamped_at
    assert _said(answer.change) == ("revised", "u2", None)


async def test_a_copy_of_a_redacted_version_with_its_text_moves_no_time(store: Store) -> None:
    """Fails when a pin written after the change makes the row stand behind its claim since
    then: a redaction keeps the hash, which says that the text is the same."""
    store.versions[NS] = [
        replace(WRITTEN, redacted_at=T0 + timedelta(minutes=60)),
        STOOD,
        REVISED,
        ver(NOTE, 9, "n1", pinned=True),
    ]
    answer = await _still()
    assert answer is not None and answer.stood == WRITTEN.stamped_at
    assert _said(answer.change) == ("revised", "u2", None)


async def test_a_text_not_read_in_the_rounds_leaves_only_its_own_ask_open(store: Store) -> None:
    """Fails when one row rewritten often takes the answers of every other row with it."""
    often = NOTE._replace(memory_key="setup/ci")
    # A round reads the text of one more version of a run.
    copies = [ver(often, i - 10, f"c{i}") for i in range(upstream._TEXT_ROUNDS + 2)]
    store.versions[NS] += copies
    store.texts = {v.version: f'"Run the{" " * i} tests."' for i, v in enumerate(copies, 1)}
    asks = [
        upstream.Ask(ref, DECISION, DECISION.memory_key, STOOD.version, since=STOOD.stamped_at)
        for ref in (NOTE, often)
    ]
    found = await upstream.still_changed("o", asks, scope=WHOLE_NAMESPACE)
    answer = found[asks[0]]
    assert answer is not None and _said(answer.change) == ("revised", "u2", None)
    assert found[asks[1]] is None
    # One version fewer, and the rounds reach the first.
    store.versions[NS].remove(copies[0])
    answer = (await upstream.still_changed("o", asks, scope=WHOLE_NAMESPACE))[asks[1]]
    assert answer is not None and answer.stood == copies[1].stamped_at


async def test_the_two_may_live_in_different_namespaces(store: Store) -> None:
    """A private note about the team's work lies in its owner's own namespace."""
    answer = await _still(NOTE._replace(namespace=OTHER))
    assert answer is not None and _said(answer.change) == ("revised", "u2", None)
    # Another namespace's history is not the decision's.
    store.versions = {NS: [WRITTEN], OTHER: [WRITTEN, STOOD, REVISED]}
    assert await _still(NOTE._replace(namespace=OTHER)) is None


async def test_every_ask_of_a_page_is_judged_on_one_read_a_namespace(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[tuple[str, list[str]]] = []

    async def ladder(org: str, namespace: str, keys: list[str], **kw: Any) -> Any:
        reads.append((namespace, keys))
        await asyncio.sleep(0)
        return await store.ladder_versions(org, namespace, keys, **kw)

    monkeypatch.setattr(upstream_reads, "ladder_versions", ladder)
    asks = [
        upstream.Ask(ref, DECISION, DECISION.memory_key, STOOD.version, since=STOOD.stamped_at)
        for ref in (NOTE, NOTE._replace(namespace=OTHER))
    ]
    found = await upstream.still_changed("o", asks, scope=WHOLE_NAMESPACE)
    assert set(found) == set(asks)
    assert sorted(reads) == [
        (OTHER, [NOTE.memory_key]),
        (NS, [DECISION.memory_key, NOTE.memory_key]),
    ]
