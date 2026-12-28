"""What a person erasure reads of a decision to judge it again (`speaker_decisions`), over
fake store reads: `texts_of` answers each served decision's record fields and the quotes
of its served edges, under the record of the decision's own identity; `find_decisions`
answers the quotes that are the person's turns, which a record keeps whole, and the runs
of the person's words a decision holds; for a caller that lists the decisions it finds
(`with_class`) it names the class each one's text is read by, as `served_outcomes` does
on each outcome it lists.

A defect these fail on: a tombstoned decision judged, a deleted edge's quote read as the
decision's, another identity's record read for a key, one record read per key rather
than per namespace, a quote of the person's turn shorter than a run left out of
`turn_quotes`, a run of the person's words a decision holds left out of its `runs`, a
listed decision named by another class than `decision.read_class` gives for its writer's
row and that writer's active record, a record read sent for a caller that lists no
class, or a class named after its read failed."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.erasure.domain import speaker_match as sm
from server.memory.app import decision_versions_read, speaker_decisions
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import People
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.lineage import LineageEdge, MemoryKey, Quote
from server.memory.store import decision_sources, records
from server.memory.store.records import DecisionRecord

AGENT = "extractor"
DOC = "zoom://acme/meetings/planning"
K1: MemoryKey = ("eng", AGENT, "-", "-", "decision:k1")
K2: MemoryKey = ("ops", AGENT, "-", "-", "decision:k2")
K3: MemoryKey = ("eng", AGENT, "-", "-", "decision:k3")
GONE: MemoryKey = ("eng", AGENT, "-", "-", "decision:gone")


def _quote(text: str, turn_id: int | None = None, speaker: str = "") -> Quote:
    return Quote(text, turn_id, speaker, None, None, None, "")


def _row(key: MemoryKey, **over: Any) -> SimpleNamespace:
    base: dict[str, Any] = dict(
        org="acme",
        namespace=key[0],
        agent=key[1],
        user_id=key[2],
        session_id=key[3],
        memory_key=key[4],
        memory_id=f"m-{key[4]}",
        status="active",
        tombstoned_at=None,
        pinned=False,
        verified_by="",
        verified_sha256="",
        content_sha256="sha-now",
        value="Decided.",
        tags=["decision"],
        source_class="",
    )
    base.update(over)
    return SimpleNamespace(**base)


def _edge(key: MemoryKey, quotes: tuple[Quote, ...], **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="acme",
        key=key,
        doc_namespace="eng",
        source_uri=DOC,
        memory_id=f"m-{key[4]}",
        section="",
        doc_revision=3,
        origin="meeting",
        item_type="meeting_transcript",
        item_time=None,
        quotes=quotes,
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
    )
    base.update(over)
    return LineageEdge(**base)


def _record(key: MemoryKey, outcome: str, *, agent: str = AGENT) -> DecisionRecord:
    return DecisionRecord(
        key[4], f'{{"outcome": "{outcome}"}}', datetime(2026, 11, 3), False, "r1", (agent, "-", "-")
    )


class _Store:
    """The memory rows, edges and records the reads answer, and what each read asked."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.rows: dict[MemoryKey, SimpleNamespace] = {}
        self.edges: list[LineageEdge] = []
        self.records: dict[str, list[DecisionRecord]] = {}
        self.record_reads: list[tuple[str, list[str]]] = []
        self.edge_reads = 0
        monkeypatch.setattr(speaker_decisions, "memory_rows_by_identity_keys", self.rows_of)
        monkeypatch.setattr(decision_sources, "edges_of_decisions", self.edges_of_decisions)
        monkeypatch.setattr(decision_sources, "edges_of_documents", self.edges_of_documents)
        monkeypatch.setattr(decision_sources, "content_authors", self.content_authors)
        monkeypatch.setattr(records, "active_decision_records", self.active)
        monkeypatch.setattr(decision_versions_read, "versions", self.versions)

    async def rows_of(self, keys: Any) -> dict[Any, Any]:
        return {k6: self.rows[k6[1:]] for k6 in keys if k6[1:] in self.rows}

    async def edges_of_decisions(self, org: str, keys: Any) -> dict[Any, list[LineageEdge]]:
        self.edge_reads += 1
        out: dict[Any, list[LineageEdge]] = {}
        for e in self.edges:
            if e.key in keys:
                out.setdefault(e.key, []).append(e)
        return out

    async def edges_of_documents(self, org: str, ns: str, uris: Any) -> list[LineageEdge]:
        return [e for e in self.edges if e.doc_namespace == ns and e.source_uri in uris]

    async def content_authors(self, org: str, ns: str, pairs: Any) -> dict[str, str]:
        return {}

    async def versions(self, org: str, ns: str, keys: Any, **kw: Any) -> dict[MemoryKey, list[Any]]:
        """Each active record as its writer's one version, which every untagged edge supports."""
        return {
            (ns, *r.identity, r.memory_key): [
                VersionRead(
                    version_id=r.record_id,
                    said_at=None,
                    ingested_at=r.created_at,
                    status="active",
                    current=True,
                    texts={k: str(v) for k, v in parse_record_json(r.record_json).items()},
                    people=People(),
                    edges=(),
                    memory_versions=(),
                )
            ]
            for r in self.records.get(ns, [])
            if r.memory_key in keys
        }

    async def active(self, org: str, ns: str, keys: list[str]) -> list[DecisionRecord]:
        self.record_reads.append((ns, list(keys)))
        return [r for r in self.records.get(ns, []) if r.memory_key in keys]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    return _Store(monkeypatch)


async def test_texts_of_reads_each_served_decision_by_its_own_record_and_served_edges(
    store: _Store,
) -> None:
    store.rows = {K1: _row(K1), K2: _row(K2), GONE: _row(GONE, tombstoned_at=datetime(2026, 1, 1))}
    store.edges = [
        _edge(K1, (_quote("Ship it Friday."),)),
        _edge(K1, (_quote("An old quote."),), state="deleted", source_uri="zoom://old"),
        _edge(K2, (_quote("Demo on Monday."),), doc_namespace="ops"),
    ]
    store.records = {
        "eng": [_record(K1, "We ship on Friday"), _record(K1, "Another writer's", agent="w")],
    }
    texts = await speaker_decisions.texts_of("acme", [K2, K1, GONE])
    assert texts == {
        K1: ["We ship on Friday", "Ship it Friday."],
        # No record of its own: its served edges' quotes alone.
        K2: ["Demo on Monday."],
    }
    assert store.edge_reads == 1
    assert store.record_reads == [("eng", ["decision:k1"]), ("ops", ["decision:k2"])]


async def test_texts_of_reads_nothing_more_when_no_key_is_served(store: _Store) -> None:
    store.rows = {GONE: _row(GONE, status="tombstoned")}
    assert await speaker_decisions.texts_of("acme", [GONE, K1]) == {}
    assert (store.edge_reads, store.record_reads) == (0, [])


async def test_a_found_decision_keeps_its_quotes_of_the_persons_turns(store: _Store) -> None:
    """The quote of the person's turn at the revision read and the quote naming their
    label are kept with their document, however short; a quote of the turn at another
    revision and another speaker's quote are not."""
    store.rows = {K1: _row(K1)}
    store.edges = [
        _edge(
            K1,
            (
                _quote("Ship it Friday.", turn_id=2),
                _quote("Agreed.", speaker="Ana Ruiz"),
                _quote("Demo on Monday.", turn_id=4, speaker="Ben Ode"),
            ),
        ),
        _edge(K1, (_quote("Old words.", turn_id=2),), source_uri="zoom://old", doc_revision=1),
    ]
    store.records = {"eng": [_record(K1, "We ship on Friday")]}
    [found] = await speaker_decisions.find_decisions(
        "acme",
        "eng",
        {DOC: set(), "zoom://old": set()},
        person_labels={DOC: frozenset({"ana ruiz"})},
        person_turn_ids={(DOC, 3): frozenset({2}), ("zoom://old", 3): frozenset({2})},
        needles=frozenset(),
    )
    assert found.quoting
    assert found.turn_quotes == ((DOC, "Agreed."), (DOC, "Ship it Friday."))
    assert found.sources == (DOC, "zoom://old")


async def test_a_found_decision_keeps_the_runs_of_the_persons_words_its_texts_hold(
    store: _Store,
) -> None:
    """A decision that quotes no turn of the person's but holds a run of their words keeps
    the runs it holds, of those it was judged against, and no other."""
    store.rows = {K1: _row(K1)}
    store.edges = [_edge(K1, (_quote("Ship it."),))]
    store.records = {"eng": [_record(K1, "We will ship the export on Friday after the review")]}
    said = sm.quote_runs(["We will ship the export on Friday after the security review"])
    [found] = await speaker_decisions.find_decisions(
        "acme",
        "eng",
        {DOC: said},
        person_labels={},
        person_turn_ids={},
        needles=frozenset(),
    )
    assert (found.quoting, found.turn_quotes) == (True, ())
    assert found.runs == sm.quote_runs(["We will ship the export on Friday after the"])


def _turn_edge() -> LineageEdge:
    """An edge of K1 whose one quote is turn 2 of DOC at revision 3."""
    return _edge(K1, (_quote("Ship it Friday.", turn_id=2),))


async def _found(**kw: Any) -> list[speaker_decisions.FoundDecision]:
    """The decisions found from DOC for a person who holds turn 2 of its revision 3."""
    return await speaker_decisions.find_decisions(
        "acme",
        "eng",
        {DOC: set()},
        person_labels={},
        person_turn_ids={(DOC, 3): frozenset({2})},
        needles=frozenset(),
        **kw,
    )


# (the class the writer's row stores, the class its active record stores or None for a
# writer with no active record, the class the found decision names). `contact` is a
# class Loom does not know.
@pytest.mark.parametrize(
    ("row_class", "record_class", "named"),
    [
        ("asserted", "imported", "imported"),
        ("asserted", "external", "external"),
        ("asserted", "contact", "imported"),
        ("extracted", "imported", "imported"),
        ("external", "imported", "imported"),
        ("", "", "imported"),
        ("contact", "", "imported"),
        ("imported", "asserted", "imported"),
        ("asserted", "", ""),
        ("asserted", "asserted", ""),
        ("", None, "imported"),
        ("external", None, "external"),
        ("asserted", None, ""),
    ],
)
async def test_a_found_decision_names_the_class_its_text_is_read_by(
    store: _Store, row_class: str, record_class: str | None, named: str
) -> None:
    """With `with_class` a found decision names the class `decision.read_class` gives for
    its writer's row and that writer's active record, beside the record's outcome (the
    row's text for a writer with no active record), from one record read a namespace."""
    store.rows = {K1: _row(K1, source_class=row_class)}
    store.edges = [_turn_edge()]
    if record_class is not None:
        record = _record(K1, "We ship on Friday")._replace(source_class=record_class)
        store.records = {"eng": [record]}
    [found] = await _found(with_class=True)
    assert found.source_class == named
    assert found.outcome == ("Decided." if record_class is None else "We ship on Friday")
    assert store.record_reads == [("eng", ["decision:k1"])]


async def test_a_decision_found_for_an_erasure_names_no_class_and_sends_no_class_read(
    store: _Store,
) -> None:
    """Without `with_class`, as a person erasure calls it, `find_decisions` reads no
    record's class and its found decisions name none."""
    store.rows = {K1: _row(K1, source_class="imported")}
    store.edges = [_turn_edge()]
    store.records = {"eng": [_record(K1, "We ship on Friday")._replace(source_class="imported")]}
    [found] = await _found()
    assert found.source_class == ""
    assert store.record_reads == []
    assert found.quoting
    assert found.turn_quotes == ((DOC, "Ship it Friday."),)
    assert found.sources == (DOC,)


async def test_a_listed_outcome_names_the_class_its_decision_is_read_by(store: _Store) -> None:
    """`served_outcomes` names, beside each served row's text, the class
    `decision.read_class` gives for its writer's row and that writer's active record;
    another writer's record at the key lends none. One record read a namespace holds
    every key of it; a tombstoned decision is in no answer."""
    store.rows = {
        K1: _row(K1, source_class="asserted"),
        K2: _row(K2),
        K3: _row(K3, source_class="external"),
        GONE: _row(GONE, tombstoned_at=datetime(2026, 1, 1)),
    }
    store.records = {
        "eng": [
            _record(K1, "We ship on Friday")._replace(source_class="imported"),
            _record(K3, "Another writer's", agent="w")._replace(source_class="imported"),
        ]
    }
    assert await speaker_decisions.served_outcomes("acme", [K2, K3, K1, GONE]) == {
        K1: ("m-decision:k1", "Decided.", "imported"),
        # No class on its row and no active record: read as copied.
        K2: ("m-decision:k2", "Decided.", "imported"),
        # The record at its key is another writer's: its row's class alone.
        K3: ("m-decision:k3", "Decided.", "external"),
    }
    assert store.record_reads == [
        ("eng", ["decision:k1", "decision:k3"]),
        ("ops", ["decision:k2"]),
    ]


async def test_a_class_read_that_fails_fails_the_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record read that raises fails the read that names a class by it, so no decision
    is listed under a class its record was not read for; a call that asks for no class
    sends no such read and still answers."""
    store.rows = {K1: _row(K1, source_class="asserted")}
    store.edges = [_turn_edge()]
    store.records = {"eng": [_record(K1, "We ship on Friday")._replace(source_class="imported")]}

    async def failing(org: str, ns: str, keys: list[str]) -> list[DecisionRecord]:
        raise RuntimeError("the record read failed")

    monkeypatch.setattr(records, "active_decision_records", failing)
    with pytest.raises(RuntimeError, match="the record read failed"):
        await _found(with_class=True)
    with pytest.raises(RuntimeError, match="the record read failed"):
        await speaker_decisions.served_outcomes("acme", [K1])
    [found] = await _found()
    assert (found.quoting, found.source_class) == (True, "")
