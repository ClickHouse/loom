"""What a person erasure reads of a decision to judge it again (`speaker_decisions`), over
fake store reads: `texts_of` answers each served decision's record fields and the quotes
of its served edges, under the record of the decision's own identity; `find_decisions`
answers the quotes that are the person's turns, which a record keeps whole, and the runs
of the person's words a decision holds, and names on each decision it finds the class its
text is read by (`decision.read_class`), from its writer's row and the record of its
current version, the row alone with no record version, with no record read of its own;
`served_outcomes` lists each row's text under the class of the row and of its writer's
active record, the strictest class where that writer holds two.

A defect these fail on: a tombstoned decision judged, a deleted edge's quote read as the
decision's, another identity's record read for a key, one record read per key rather
than per namespace, a quote of the person's turn shorter than a run left out of
`turn_quotes`, a run of the person's words a decision holds left out of its `runs`, a
found decision named by another class than `decision.read_class` gives for its writer's
row and the record of its current version, a listed outcome named by a class less strict
than one of its writer's active records stores, a record read `find_decisions` sends of
its own, a class named after its read failed, an outcome listed for a decision whose
row is of sensitivity `high`, or an erasure's text read that misses a decision a labelled
write stored in the derived shadow."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.naming import shadow_of
from server.erasure.domain import speaker_match as sm
from server.memory.app import decision_purge, decision_versions_read, speaker_decisions
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_people import People
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.lineage import LineageEdge, MemoryKey, Quote
from server.memory.store import decision_proposals, decision_sources, records
from server.memory.store.records import DecisionRecord, KindRecord

AGENT = "extractor"
DOC = "zoom://acme/meetings/planning"
K1: MemoryKey = ("eng", AGENT, "-", "-", "decision:k1")
K2: MemoryKey = ("ops", AGENT, "-", "-", "decision:k2")
K3: MemoryKey = ("eng", AGENT, "-", "-", "decision:k3")
GONE: MemoryKey = ("eng", AGENT, "-", "-", "decision:gone")
# The version read itself, kept before `_Store` puts its stand-in in its place.
_versions = decision_versions_read.versions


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
        sensitivity="",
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
        monkeypatch.setattr(decision_purge, "memory_rows_by_identity_keys", self.rows_of)
        monkeypatch.setattr(decision_sources, "edges_of_decisions", self.edges_of_decisions)
        monkeypatch.setattr(decision_sources, "edges_of_documents", self.edges_of_documents)
        monkeypatch.setattr(decision_sources, "content_authors", self.content_authors)
        monkeypatch.setattr(records, "active_decision_records", self.active)
        monkeypatch.setattr(decision_versions_read, "versions", self.versions)

    async def rows_of(self, keys: Any, **_kw: Any) -> dict[Any, Any]:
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
                    source_class=r.source_class,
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


def _held(
    key: MemoryKey,
    rid: str,
    outcome: str,
    source_class: str,
    *,
    day: int = 3,
    status: str = "active",
) -> KindRecord:
    """A record of `key`'s writer, active unless `status` says otherwise, as the record
    history answers it."""
    return KindRecord(
        key[4],
        (key[1], key[2], key[3]),
        rid,
        f'{{"outcome": "{outcome}"}}',
        datetime(2026, 11, day),
        status,
        source_class=source_class,
    )


def _version_read(monkeypatch: pytest.MonkeyPatch, held: list[KindRecord]) -> list[list[Any]]:
    """Put the version read itself back, over the store's active read: the record history
    answers the records of `held` whose writers it is asked for, oldest first, and no
    memory version, first version or proposal is stored. Answers the history reads."""
    reads: list[list[Any]] = []

    async def history(org: str, ns: str, schema: str, writers: Any) -> list[KindRecord]:
        reads.append(list(writers))
        mine = [r for r in held if (r.memory_key, *r.identity) in writers]
        return sorted(mine, key=lambda r: r.created_at)

    async def nothing(*_a: Any, **_kw: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(decision_versions_read, "versions", _versions)
    monkeypatch.setattr(records, "kind_record_history", history)
    monkeypatch.setattr(records, "writer_versions", nothing)
    monkeypatch.setattr(records, "first_versions", nothing)
    monkeypatch.setattr(decision_proposals, "stored_of", nothing)
    return reads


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


# Fails when an erasure reads a decision's texts under the namespace's name alone: a
# labelled write stored it in the derived shadow and left a move's tombstone here, so the
# erasure finds no text of it, drops the quoting decision it leaves from its record, and
# records a naming one with no label set, which a later preview lists unchecked.
@pytest.mark.parametrize("versioned", [True, False], ids=["versions", "no-record-version"])
async def test_an_erasures_text_reads_take_a_decision_stored_in_the_shadow(
    store: _Store, versioned: bool
) -> None:
    moved: MemoryKey = (shadow_of("eng"), *K1[1:])
    gone = datetime(2026, 1, 1)
    store.rows = {
        K1: _row(K1, tombstoned_at=gone, source_trace=SUPERSEDED_TRACE),
        moved: _row(moved, label_set_id=7),
    }
    store.edges = [_edge(K1, (_quote("Ship it Friday."),))]
    if versioned:
        store.records = {"eng": [_record(K1, "We ship on Friday")]}
    # A read of the namespace serves none of it, as a preview's.
    assert await speaker_decisions.texts_of("acme", [K1]) == {}
    rows = await speaker_decisions.stored_rows("acme", [K1])
    assert {k: (r.namespace, r.label_set_id) for k, r in rows.items()} == {
        K1: (shadow_of("eng"), 7)
    }
    whole = ["We ship on Friday", "Ship it Friday."] if versioned else ["Ship it Friday."]
    assert await speaker_decisions.texts_of("acme", [K1], apart=True) == {K1: whole}
    every = ["We ship on Friday"] if versioned else ["Ship it Friday."]
    assert await speaker_decisions.every_text_of("acme", rows) == {K1: every}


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


async def _found() -> list[speaker_decisions.FoundDecision]:
    """The decisions found from DOC for a person who holds turn 2 of its revision 3."""
    return await speaker_decisions.find_decisions(
        "acme",
        "eng",
        {DOC: set()},
        person_labels={},
        person_turn_ids={(DOC, 3): frozenset({2})},
        needles=frozenset(),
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
    """A found decision names the class `decision.read_class` gives for its writer's row
    and the record of its current version, beside that record's outcome (the row's text
    and the row's class alone with no record version), with no record read of its own."""
    store.rows = {K1: _row(K1, source_class=row_class)}
    store.edges = [_turn_edge()]
    if record_class is not None:
        record = _record(K1, "We ship on Friday")._replace(source_class=record_class)
        store.records = {"eng": [record]}
    [found] = await _found()
    assert found.source_class == named
    assert found.outcome == ("Decided." if record_class is None else "We ship on Friday")
    assert store.record_reads == []


@pytest.mark.parametrize(
    ("record_class", "other_class", "named"),
    [("imported", "asserted", "imported"), ("asserted", "imported", "")],
)
async def test_a_found_decision_names_the_class_of_the_record_its_outcome_is_read_from(
    store: _Store,
    monkeypatch: pytest.MonkeyPatch,
    record_class: str,
    other_class: str,
    named: str,
) -> None:
    """Over the version read itself: a found decision lists the outcome of the record the
    record history answers as its current version and names that record's class."""
    store.rows = {K1: _row(K1, source_class="asserted")}
    store.edges = [_turn_edge()]
    store.records = {
        "eng": [_record(K1, "We ship on Monday")._replace(record_id="r2", source_class=other_class)]
    }
    _version_read(monkeypatch, [_held(K1, "r1", "We ship on Friday", record_class)])
    [found] = await _found()
    assert (found.outcome, found.source_class) == ("We ship on Friday", named)


@pytest.mark.parametrize(
    ("earlier_class", "current_class", "named"),
    [("imported", "asserted", ""), ("asserted", "imported", "imported")],
)
async def test_a_found_decision_of_a_revised_record_names_its_current_record_s_class(
    store: _Store,
    monkeypatch: pytest.MonkeyPatch,
    earlier_class: str,
    current_class: str,
    named: str,
) -> None:
    """Over the version read itself: where a superseded record of its writer comes before
    the active one, the found decision lists the active record's outcome and names that
    record's class."""
    store.rows = {K1: _row(K1, source_class="asserted")}
    store.edges = [_turn_edge()]
    store.records = {"eng": [_record(K1, "We ship on Friday")._replace(source_class=current_class)]}
    _version_read(
        monkeypatch,
        [
            _held(K1, "r0", "We ship on Monday", earlier_class, day=2, status="superseded"),
            _held(K1, "r1", "We ship on Friday", current_class),
        ],
    )
    [found] = await _found()
    assert (found.outcome, found.source_class) == ("We ship on Friday", named)


@pytest.mark.parametrize(
    ("earlier_class", "latest_class", "named"),
    [("imported", "asserted", ""), ("asserted", "imported", "imported")],
)
async def test_a_found_decision_with_no_active_record_in_its_history_names_its_latest_record_s_class(
    store: _Store,
    monkeypatch: pytest.MonkeyPatch,
    earlier_class: str,
    latest_class: str,
    named: str,
) -> None:
    """Over the version read itself: where the record history answers no active record of
    its writer, the found decision lists the outcome of the version said latest, which an
    edge tagged with that record supports, and names that record's class."""
    store.rows = {K1: _row(K1, source_class="asserted")}
    store.edges = [_edge(K1, (_quote("Ship it Friday.", turn_id=2),), record_ids=("r1",))]
    store.records = {"eng": [_record(K1, "We ship on Friday")._replace(source_class=latest_class)]}
    _version_read(
        monkeypatch,
        [
            _held(K1, "r0", "We ship on Monday", earlier_class, day=2, status="superseded"),
            _held(K1, "r1", "We ship on Friday", latest_class, status="superseded"),
        ],
    )
    [found] = await _found()
    assert (found.outcome, found.source_class) == ("We ship on Friday", named)


async def test_a_found_decision_whose_current_record_holds_no_outcome_names_that_record_s_class(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the version read itself: where the record of its current version holds no
    outcome, the found decision lists its row's text and names the class
    `decision.read_class` gives for the row and that record."""
    store.rows = {K1: _row(K1, source_class="asserted")}
    store.edges = [_turn_edge()]
    store.records = {"eng": [_record(K1, "")._replace(source_class="imported")]}
    _version_read(monkeypatch, [_held(K1, "r1", "", "imported")])
    [found] = await _found()
    assert (found.outcome, found.source_class) == ("Decided.", "imported")


@pytest.mark.parametrize("held_by", ["another writer", "nobody"])
async def test_a_found_decision_with_no_record_version_of_its_writer_names_its_row_s_class(
    store: _Store, monkeypatch: pytest.MonkeyPatch, held_by: str
) -> None:
    """Over the version read itself: a found decision whose writer the record history
    answers no record of lists its row's text and names its row's class alone, where the
    record at the key is another writer's and where the history answers none."""
    store.rows = {K1: _row(K1, source_class="external")}
    store.edges = [_turn_edge()]
    writer = "w" if held_by == "another writer" else AGENT
    store.records = {
        "eng": [_record(K1, "We ship on Friday", agent=writer)._replace(source_class="imported")]
    }
    theirs: MemoryKey = (K1[0], "w", K1[2], K1[3], K1[4])
    held = [_held(theirs, "r1", "We ship on Friday", "imported")]
    _version_read(monkeypatch, held if held_by == "another writer" else [])
    [found] = await _found()
    assert (found.outcome, found.source_class) == ("Decided.", "external")


async def test_a_page_of_found_decisions_sends_one_record_read_a_namespace(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the version read itself: two decisions of one namespace are each found with
    their record's outcome and class, from the one active read and the one history read
    the version read sends for the namespace."""
    store.rows = {K1: _row(K1, source_class="asserted"), K3: _row(K3, source_class="asserted")}
    store.edges = [_turn_edge(), _edge(K3, (_quote("Demo on Monday.", turn_id=2),))]
    store.records = {
        "eng": [
            _record(K1, "We ship on Friday")._replace(source_class="imported"),
            _record(K3, "We demo on Monday")._replace(record_id="r3", source_class="external"),
        ]
    }
    history_reads = _version_read(
        monkeypatch,
        [
            _held(K1, "r1", "We ship on Friday", "imported"),
            _held(K3, "r3", "We demo on Monday", "external"),
        ],
    )
    found = await _found()
    assert [(f.key, f.outcome, f.source_class) for f in found] == [
        (K1, "We ship on Friday", "imported"),
        (K3, "We demo on Monday", "external"),
    ]
    assert store.record_reads == [("eng", ["decision:k1", "decision:k3"])]
    assert len(history_reads) == 1


@pytest.mark.parametrize(
    ("older_class", "newer_class", "named"),
    [("asserted", "imported", ""), ("imported", "asserted", "imported")],
)
@pytest.mark.parametrize("newer_first", [False, True])
async def test_a_found_decision_whose_writer_holds_two_active_records_names_its_current_record_s_class(
    store: _Store,
    monkeypatch: pytest.MonkeyPatch,
    older_class: str,
    newer_class: str,
    named: str,
    newer_first: bool,
) -> None:
    """Over the version read itself: where one writer holds two active records at a key,
    the found decision lists the outcome of the record the version read takes as current,
    the older, and names that record's class, in whichever order the active read answers
    the two."""
    store.rows = {K1: _row(K1, source_class="asserted")}
    store.edges = [_turn_edge()]
    older = _record(K1, "We ship on Friday")._replace(source_class=older_class)
    newer = _record(K1, "We ship on Monday")._replace(record_id="r2", source_class=newer_class)
    store.records = {"eng": [newer, older] if newer_first else [older, newer]}
    _version_read(
        monkeypatch,
        [
            _held(K1, "r2", "We ship on Monday", newer_class, day=4),
            _held(K1, "r1", "We ship on Friday", older_class),
        ],
    )
    [found] = await _found()
    assert (found.outcome, found.source_class) == ("We ship on Friday", named)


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


# The classes its writer's two active records store, in the order the read answers them,
# and the class the listed outcome names; the row stores `asserted`.
@pytest.mark.parametrize(
    ("first", "second", "named"),
    [
        ("asserted", "imported", "imported"),
        ("imported", "asserted", "imported"),
        ("", "external", "external"),
        ("", "", ""),
    ],
)
async def test_a_listed_outcome_names_the_strictest_class_of_its_writer_s_active_records(
    store: _Store, first: str, second: str, named: str
) -> None:
    """`served_outcomes` lists the row's text under `decision.read_class` of the row and
    the strictest class its writer's active records at the key store, in whichever order
    the read answers them; a writer whose active records store none is read by the row
    alone. One record read."""
    store.rows = {K1: _row(K1, source_class="asserted")}
    store.records = {
        "eng": [
            _record(K1, "We ship on Friday")._replace(source_class=first),
            _record(K1, "We ship on Monday")._replace(record_id="r2", source_class=second),
        ]
    }
    assert await speaker_decisions.served_outcomes("acme", [K1]) == {
        K1: ("m-decision:k1", "Decided.", named)
    }
    assert store.record_reads == [("eng", ["decision:k1"])]


async def test_a_class_read_that_fails_fails_the_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record read that raises fails the read that names a class by it, so no decision
    is listed under a class its record was not read for: `served_outcomes` on its active
    read, and `find_decisions` over the version read itself on its active read and on
    its record history read."""
    store.rows = {K1: _row(K1, source_class="asserted")}
    store.edges = [_turn_edge()]
    store.records = {"eng": [_record(K1, "We ship on Friday")._replace(source_class="imported")]}

    async def failing(org: str, ns: str, keys: list[str]) -> list[DecisionRecord]:
        raise RuntimeError("the record read failed")

    _version_read(monkeypatch, [_held(K1, "r1", "We ship on Friday", "imported")])
    monkeypatch.setattr(records, "active_decision_records", failing)
    with pytest.raises(RuntimeError, match="the record read failed"):
        await speaker_decisions.served_outcomes("acme", [K1])
    with pytest.raises(RuntimeError, match="the record read failed"):
        await _found()

    async def failing_history(org: str, ns: str, schema: str, writers: Any) -> list[KindRecord]:
        raise RuntimeError("the record history read failed")

    monkeypatch.setattr(records, "active_decision_records", store.active)
    monkeypatch.setattr(records, "kind_record_history", failing_history)
    with pytest.raises(RuntimeError, match="the record history read failed"):
        await _found()


@pytest.mark.parametrize("recorded", [True, False], ids=["an active record", "no record version"])
async def test_a_found_decision_of_sensitivity_high_is_found_without_its_outcome(
    store: _Store, recorded: bool
) -> None:
    """A decision whose row is of sensitivity `high` is found with an empty outcome and
    with every other field as for a row of no label: its judgement, class, sources, turn
    quotes, runs, frozen reason, quoted versions and `versioned`, over a pinned row and
    texts that hold a run of the person's words. The outcome of the unlabelled row is its
    current record's, and its row's text with no record version."""
    said = "We will ship the export on Friday after the review"
    store.edges = [_edge(K1, (_quote(said, turn_id=2),))]
    if recorded:
        store.records = {"eng": [_record(K1, said)]}

    async def found() -> speaker_decisions.FoundDecision:
        [one] = await speaker_decisions.find_decisions(
            "acme",
            "eng",
            {DOC: sm.quote_runs([said])},
            person_labels={},
            person_turn_ids={(DOC, 3): frozenset({2})},
            needles=frozenset(),
        )
        return one

    store.rows = {K1: _row(K1, pinned=True)}
    plain = await found()
    store.rows = {K1: _row(K1, pinned=True, sensitivity="high")}
    high = await found()
    assert (plain.outcome, plain.quoting, plain.versioned) == (
        said if recorded else "Decided.",
        True,
        recorded,
    )
    assert plain.runs and plain.frozen_by and plain.turn_quotes
    assert plain.quoted == (frozenset({"r1"}) if recorded else frozenset())
    assert high == replace(plain, outcome="")


async def test_a_found_decision_reads_its_own_restore_whichever_edge_comes_first(
    store: _Store,
) -> None:
    """A decision a person restored, its own edge at the meeting kept for the restore, is
    found after an earlier incarnation's edge there kept for a restore of that row. Fails
    when the earlier edge is read first: it names another row, so the decision is found
    with no frozen reason."""
    said = "We will ship the export on Friday after the review"
    kept: dict[str, Any] = dict(state="kept", cause="deleted", kept_by="restored")
    store.rows = {K1: _row(K1)}
    store.edges = [
        _edge(K1, (), memory_id="m-earlier", **kept),
        _edge(K1, (_quote(said, turn_id=2),), **kept),
    ]
    [found] = await speaker_decisions.find_decisions(
        "acme",
        "eng",
        {DOC: sm.quote_runs([said])},
        person_labels={},
        person_turn_ids={(DOC, 3): frozenset({2})},
        needles=frozenset(),
    )
    assert found.frozen_by == "restored"


async def test_a_listed_outcome_is_empty_for_a_decision_of_sensitivity_high(store: _Store) -> None:
    """`served_outcomes` lists a row of sensitivity `high` with an empty outcome beside its
    id and class, and a row of any other label with the first OUTCOME_CHARS characters of
    its text."""
    store.rows = {
        K1: _row(K1, sensitivity="high"),
        K2: _row(K2, sensitivity="medium"),
        K3: _row(K3, sensitivity="low", value="w" * (speaker_decisions.OUTCOME_CHARS + 50)),
    }
    assert await speaker_decisions.served_outcomes("acme", [K1, K2, K3]) == {
        K1: ("m-decision:k1", "", "imported"),
        K2: ("m-decision:k2", "Decided.", "imported"),
        K3: ("m-decision:k3", "w" * speaker_decisions.OUTCOME_CHARS, "imported"),
    }


@pytest.mark.parametrize(
    "row", [SimpleNamespace(), {}], ids=["an object without the field", "a mapping without the key"]
)
def test_a_row_handed_over_without_its_sensitivity_lists_no_outcome(row: Any) -> None:
    """A row handed over without its `sensitivity` lists no outcome: the rule is the
    decision reads' (`decision_trust._value_withheld`), which serve no value of a row they
    cannot tell from a `high` one. A row that carries an empty label lists its text."""
    assert speaker_decisions._listed_outcome(row, "Decided.") == ""
    assert speaker_decisions._listed_outcome(_row(K1), "Decided.") == "Decided."
