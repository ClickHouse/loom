"""knowledge.suites.decision_sample action=report without ClickHouse: the figures of each
half and their gate, quote offsets made relative to a turn, the people a settlement or a
figure names, the stored body, and the report over an in-memory task that reads as
`FINAL` does: reviews scored per origin and per source, labelled documents scored
against their settled gold, one report row written, answered as written and read back by
a later `get`, the head, text and edge reads bound a form field of addresses at a time, and
the gauge probe of the reports below the gate with its runbook's query."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch_params, label_scope
from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS
from server.core.diagnostics import codes_only
from server.core.hashing import served_content_sha256
from server.core.naming import shadow_of
from server.knowledge.api.models_decision_strata import (
    DecisionSampleInput,
    OriginFigures,
    SourceFigures,
)
from server.knowledge.app import coverage_tally
from server.knowledge.app import decision_strata as app
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain import hidden_text
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.store.documents import RevisionHead
from server.memory.app import decision_mirror, decision_sample
from server.memory.app.decision_sample import MinedOn, Review
from server.memory.domain.decision_people import PEOPLE_FIELDS
from server.memory.domain.decision_scope import decision_key, item_key
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.review_state import CORRECTABLE_FIELDS, ReviewOutcome, ReviewRecord
from server.memory.store import decision_reviews as review_store
from server.memory.store import decision_sample as sample_store
from server.memory.store import reads
from server.memory.store.records import JudgedRecord
from server.memory.store.rows import MemoryRow
from server.observability import otel_probes
from tests.unit.ch_fake import RecordingCH

ORG, NS, TASK = "acme", "policies", "t1"
T0 = datetime(2027, 4, 1, tzinfo=UTC)
ANA, BO, CY = "ana@example.com", "bo@example.com", "cy@example.com"
# The review read itself, which the `world` fixture replaces with its own stub.
READ_REVIEWS = decision_sample.reviews
# The reads of the mined decisions on the labelled documents, the namespace's own and the
# per-item decisions of its mirror, and the check of the per-item copies the caller's list
# admits, which `world` replaces too.
MINED_ON_ITEMS = decision_sample.mined_on_items
PER_ITEM_ON_ITEMS = decision_sample.per_item_on_items
COUNTING_PLAN = decision_mirror.counting_plan
COUNTED_COPIES = decision_mirror.counted_copies
COUNTED_RECORDS = decision_mirror.counted_records
# The counting plan the `world` fixture's checks share.
PLAN = SimpleNamespace(sources={("s1", "policies-mirror"): "policies"})


def _reviewed(
    outcome: ReviewOutcome = "correct",
    *,
    origin: str = "meeting",
    source: str = "calls",
    stated: Iterable[str] = (),
    corrected: Iterable[str] = (),
) -> ds.Reviewed:
    return ds.Reviewed(origin, source, outcome, frozenset(stated), frozenset(corrected))


def _counts(figs: Mapping[str, ds.Figure]) -> dict[str, tuple[int, int, str]]:
    return {k: (f.hits, f.n, f.state) for k, f in figs.items()}


def _nothing() -> dict[str, dict[str, ds.Figure]]:
    return {o: {k: ds.figure(k, 0, 0) for k in ds.FIGURE_KEYS} for o in ds.STRATUM_ORIGINS}


def _correct(review_id: str, before: str, after: str, *fields: str) -> ReviewRecord:
    """A person's correction of decision m1 from content `before` to `after`, changing
    `fields`."""
    return ReviewRecord(
        review_id=review_id,
        memory_id="m1",
        action="correct",
        via="decision.review",
        actor=f"human:{ANA}",
        at=T0,
        participant=False,
        sha256_before=before,
        sha256_after=after,
        fields=fields,
    )


# --- the precision half ---------------------------------------------------------------------


def test_precision_counts_the_reviewed_decisions_and_the_people_they_kept() -> None:
    reviewed = [
        _reviewed(stated={"owner", "maker"}),
        _reviewed(stated={"owner"}, corrected={"owner"}),
        # A due date the miner did not state, set by the correction, says nothing of it.
        _reviewed(stated={"maker"}, corrected={"maker", "due"}),
        _reviewed("wrong", stated={"owner"}),  # a wrong decision says nothing of its people
        _reviewed("pending", stated={"owner"}),  # nor does one nobody reviewed
        _reviewed(origin="chat", source="chat-room"),
        _reviewed(origin="elsewhere"),  # no origin of the stratum
    ]
    figs = ds.precision_figures(reviewed)
    assert list(figs) == list(ds.STRATUM_ORIGINS)
    assert list(figs["meeting"]) == list(ds.REVIEWED_KEYS)
    meeting = {k: (f.hits, f.n) for k, f in figs["meeting"].items()}
    assert meeting == {
        "decision_precision": (3, 4),
        "maker_precision": (1, 2),
        "owner_precision": (1, 2),
        "due_precision": (0, 0),
    }
    assert (figs["chat"]["decision_precision"].hits, figs["chat"]["decision_precision"].n) == (
        1,
        1,
    )


def test_every_people_figure_is_one_a_review_can_correct() -> None:
    """A people figure counts a confirmed decision's stated field as kept, which holds only
    while `decision.review` can correct that field: a correction naming every people field
    changes every field a people figure counts."""
    assert set(PEOPLE_FIELDS) <= set(CORRECTABLE_FIELDS)
    every = _correct("r1", "a", "b", *PEOPLE_FIELDS)
    assert decision_sample.corrected_people([every], current_sha256="b") == set(ds.PEOPLE_PRECISION)


def test_a_figure_over_fewer_than_the_alert_minimum_reads_too_few_and_raises_nothing() -> None:
    few = [_reviewed("wrong")] * (ds.ALERT_MIN_N - 1)
    figs = ds.report_figures(few, _nothing(), _nothing(), ("meeting", "chat"))
    assert list(figs) == ["meeting", "chat"]
    assert list(figs["meeting"]) == list(ds.FIGURE_KEYS)
    assert figs["meeting"]["decision_precision"].n == ds.ALERT_MIN_N - 1
    # Recall over no gold reads too_few as well, never fail: a fresh task raises nothing.
    assert {f.state for o in figs.values() for f in o.values()} == {"too_few"}
    assert ds.below_gate(figs) == []


def test_a_people_figure_is_gated_as_every_other_figure() -> None:
    corrected = _reviewed(stated={"maker", "owner"}, corrected={"maker", "owner"})
    kept = _reviewed(stated={"due"})
    few = ds.report_figures([corrected] * 29, _nothing(), _nothing(), ("meeting",))
    assert _counts(few["meeting"])["owner_precision"] == (0, 29, "too_few")
    assert ds.below_gate(few) == []
    figs = ds.report_figures([corrected] * 30 + [kept] * 30, _nothing(), _nothing(), ("meeting",))
    meeting = _counts(figs["meeting"])
    assert meeting["owner_precision"] == meeting["maker_precision"] == (0, 30, "fail")
    assert meeting["due_precision"] == (30, 30, "pass")
    assert ds.below_gate(figs) == ["meeting"]
    assert "not_measured" not in {f.state for f in figs["meeting"].values()}


def test_each_figure_comes_from_the_half_that_measures_it() -> None:
    reviewed = [_reviewed()] * 24 + [_reviewed("wrong")] * 6 + [_reviewed(origin="chat")] * 30
    labelled, lineage = _nothing(), _nothing()
    labelled["meeting"]["decision_recall"] = ds.figure("decision_recall", 20, 40)
    labelled["meeting"]["lineage_recall"] = ds.figure("lineage_recall", 40, 40)  # not taken
    lineage["chat"]["lineage_precision"] = ds.figure("lineage_precision", 30, 30)
    lineage["chat"]["decision_recall"] = ds.figure("decision_recall", 0, 40)  # not taken
    figs = ds.report_figures(reviewed, labelled, lineage, ("meeting", "chat"))
    assert _counts(figs["meeting"])["decision_precision"] == (24, 30, "fail")
    assert _counts(figs["meeting"])["decision_recall"] == (20, 40, "fail")
    assert _counts(figs["meeting"])["lineage_recall"] == (0, 0, "too_few")
    assert _counts(figs["chat"])["decision_precision"] == (30, 30, "pass")
    assert _counts(figs["chat"])["lineage_precision"] == (30, 30, "pass")
    assert _counts(figs["chat"])["decision_recall"] == (0, 0, "too_few")
    assert ds.below_gate(figs) == ["meeting"]


def test_source_figures_count_each_source_apart() -> None:
    reviewed = [_reviewed()] * 30 + [_reviewed("pending")] + [_reviewed(source="wiki")]
    recalled = [("wiki", True), ("wiki", False), ("calls", True)]
    figs = ds.source_figures(reviewed, recalled)
    assert list(figs) == ["calls", "wiki"]
    assert _counts(figs["calls"]) == {
        "decision_precision": (30, 30, "pass"),
        "decision_recall": (1, 1, "too_few"),
    }
    assert _counts(figs["wiki"]) == {
        "decision_precision": (1, 1, "too_few"),
        "decision_recall": (1, 2, "too_few"),
    }
    assert ds.source_figures([_reviewed("pending")], []) == {}


def test_a_correction_changes_the_people_fields_on_the_way_to_the_current_content() -> None:
    records = [
        _correct("r1", "a", "b", "owner", "outcome"),
        _correct("r2", "b", "c", "due"),
        _correct("r3", "a", "x", "decision_maker"),  # a correction the content moved past
    ]
    assert decision_sample.corrected_people(records, current_sha256="c") == {"owner", "due"}
    assert decision_sample.corrected_people(records, current_sha256="b") == {"owner"}
    assert decision_sample.corrected_people(records, current_sha256="a") == frozenset()


# --- quotes and people ----------------------------------------------------------------------


def _turn(n: int, speaker: str, start: int, end: int) -> Turn:
    return Turn(n, speaker, -1, None, None, None, start, end, "", None)


def _turn_map(*turns: Turn) -> TurnMap:
    return TurnMap("meeting", "meeting_transcript", T0, "turn", T0, "", "", (), turns, (), False)


# Three turns of a meeting: the third holds two consecutive cues of one speaker.
TURNS = (_turn(1, "Ana", 0, 15), _turn(2, "Bo", 15, 35), _turn(3, "Ana", 35, 80))


def test_a_quotes_offsets_count_in_the_turn_that_holds_its_start() -> None:
    meeting = _turn_map(*TURNS)
    # Both cues of turn 3 in one quote: one span of the turn, as a label marks it.
    assert ds.revision_span(meeting, 41, 75) == ds.Span(3, 6, 40)
    assert ds.revision_span(meeting, 15, 20) == ds.Span(2, 0, 5)
    assert ds.revision_span(meeting, 70, 120) == ds.Span(3, 35, 45), "clipped at its turn's end"
    assert ds.revision_span(None, 12, 30) == ds.Span(0, 12, 30), "a document's whole text"
    assert ds.revision_span(_turn_map(), 12, 30) == ds.Span(0, 12, 30), "a map with no turn"
    gapped = _turn_map(_turn(1, "Ana", 0, 10), _turn(2, "Bo", 20, 30))
    assert ds.revision_span(gapped, 12, 18) is None, "no turn holds its start"
    assert ds.revision_span(meeting, 90, 95) is None
    assert ds.revision_span(meeting, 5, 5) is None
    assert ds.revision_span(None, -1, 4) is None


SUPPORT = ds.Span(3, 0, 20)


def _gold(
    ref: str,
    item: str = "m1",
    support: ds.Span = SUPPORT,
    *,
    maker: ds.Span | None = None,
    owner: ds.Span | None = None,
) -> ds.GoldDecision:
    return ds.GoldDecision(ref, item, (support,), maker, owner)


def _claim(who: str, second: int, state: ds.ClaimState = "held") -> ds.ClaimRow:
    return ds.ClaimRow(who, state, T0 + timedelta(seconds=second))


def test_labels_marking_both_people_by_other_spans_are_asked_every_name_and_settle() -> None:
    # Ana, the decision maker, named by her turn and by her name; Bo, the owner, likewise.
    mine = [_gold("d1", maker=ds.Span(1), owner=ds.Span(2))]
    theirs = [_gold("x", maker=ds.Span(3, 0, 3), owner=ds.Span(2, 0, 2))]
    names = {
        ("m1", ds.Span(1)): "Ana",
        ("m1", ds.Span(3, 0, 3)): "ana",
        ("m1", ds.Span(2)): "Bo",
        ("m1", ds.Span(2, 0, 2)): "Bo",
    }
    # The owners are asked as well as the makers: the stub that records the spans names
    # everyone alike, so the check after the makers' is reached.
    assert ds.compared_people(mine, theirs) == set(names)
    claims = [_claim(ANA, 0), _claim(BO, 1)]
    labels = {"m1": {ANA: ds.Label(1, tuple(mine)), BO: ds.Label(1, tuple(theirs))}}
    assert ds.settling_people(claims, labels) == set(names)

    def person(item: str, span: ds.Span) -> str:
        return names.get((item, span), "")

    assert ds.settled_set(claims, labels, {}, person=person) == {"m1": tuple(mine)}


def test_a_disputed_set_settles_by_its_third_and_leaves_the_rest_unsettled() -> None:
    claims = [_claim(ANA, 0), _claim(BO, 1), _claim(CY, 2, "adjudicating")]
    labels = {
        "m1": {ANA: ds.Label(1, (_gold("d1"),)), BO: ds.Label(1, ())},
        "m2": {ANA: ds.Label(1, (_gold("d2", "m2"),)), BO: ds.Label(1, (_gold("y", "m2"),))},
        "m3": {ANA: ds.Label(1, (_gold("d3", "m3"),))},  # one label: not settled
    }
    adjudicated = (_gold("z", "m1"),)
    adjudications = {"m1": {CY: ds.Label(1, adjudicated)}}
    # Only the items with two labels or the third's adjudication can settle.
    assert ds.settling_items(claims, labels, adjudications) == {"m1", "m2"}
    settled = ds.settled_set(claims, labels, adjudications, person=lambda i, s: "")
    assert settled == {"m1": adjudicated, "m2": labels["m2"][ANA].decisions}
    # Without the dispute the third holds no seat, and their adjudication counts nothing.
    calm = {k: v for k, v in labels.items() if k != "m1"}
    assert ds.settled_set(claims, calm, adjudications, person=lambda i, s: "") == {
        "m2": labels["m2"][ANA].decisions
    }


def test_the_people_recall_names_are_the_owners_of_paired_decisions_stating_one() -> None:
    item = ds.label_item("m1", origin="meeting", set_id="m1", scope=NS, turns=TURNS, text_chars=0)
    items = {"m1": item}
    gold = [
        _gold("d1", maker=ds.Span(3, 0, 3), owner=ds.Span(2, 0, 2)),
        _gold("d2", ds.Span(1, 0, 5), owner=ds.Span(1)),
    ]
    mined = [
        ds.MinedDecision("k1", "meeting", (("m1", ds.Span(3, 2, 9)),), maker="Ana", owner="Bo"),
        ds.MinedDecision("k2", "meeting", (("m1", ds.Span(1, 0, 3)),)),  # states no owner
    ]
    m = ds.match(items, gold, mined, unchecked=())
    # The maker feeds only a precision figure, which the report takes from the reviews.
    assert ds.recall_people(gold, mined, m) == {("m1", ds.Span(2, 0, 2))}


def test_an_item_that_moved_drifts_under_a_holders_label_and_is_pinned_again_without() -> None:
    s = ds.SetRows("m1", "labelling", items={"m1": _row("item", "m1"), "m2": _row("item", "m2")})
    s.claims = [_claim(ANA, 0)]
    s.labels["m1"][ANA] = ds.Label(1, (_gold("d1"),))
    s.marked["m1"].append((ANA, 3))
    s.labels["m2"][BO] = ds.Label(1, (_gold("d2", "m2"),))  # BO holds no claim
    s.marked["m2"].append((BO, 3))
    assert (s.moved("m1", 4), s.moved("m2", 4)) == ("drifted", "pinned_again")
    assert (s.moved("m1", 3), s.moved("m2", 2)) == ("", "")
    # A holder's label read at another revision than the pinned one drifts it in place.
    s.marked["m2"].append((ANA, 2))
    assert s.moved("m2", 3) == "drifted"
    s.items["m1"]["state"] = "drifted"
    assert s.moved("m1", 5) == ""


# --- the stored body ------------------------------------------------------------------------


def test_a_report_body_holds_every_figure_and_reads_back_as_the_wire_models() -> None:
    figs = ds.report_figures([_reviewed()] * 30, _nothing(), _nothing(), ("meeting",))
    by_source = ds.source_figures([_reviewed()] * 30, [("calls", False)])
    body = json.loads(ds.report_to_json(figs, by_source, ds.below_gate(figs)))
    assert set(body) == {"figures", "by_source", "below"} and body["below"] == []
    meeting = OriginFigures.model_validate(body["figures"]["meeting"])
    assert meeting.decision_precision.state == "pass"
    assert (meeting.decision_precision.hits, meeting.decision_precision.n) == (30, 30)
    assert meeting.decision_precision.ci_low is not None
    assert meeting.decision_precision.ci_low < 1.0 == meeting.decision_precision.ci_high
    assert (meeting.owner_recall.value, meeting.owner_recall.ci_low) == (None, None)
    calls = SourceFigures.model_validate(body["by_source"]["calls"])
    assert (calls.decision_recall.hits, calls.decision_recall.n) == (0, 1)


# --- the report over a task -----------------------------------------------------------------

RULE = ds.SampleRule(
    origins=("meeting", "chat", "document"),
    precision_per_origin=40,
    documents_per_origin=5,
    linked=False,
    since=datetime(2027, 1, 1, tzinfo=UTC),
    until=datetime(2027, 3, 31, tzinfo=UTC),
    sources=(),
    seed=7,
)
TASK_ROW = {
    "task_id": TASK,
    "row_kind": "task",
    "state": "open",
    "body": ds.rule_to_json(RULE),
    "expires_at": datetime(2027, 9, 28),
}


def _input(action: str, **fields: Any) -> DecisionSampleInput:
    return DecisionSampleInput(org=ORG, namespace=NS, action=action, **fields)


def _row(row_kind: str, item_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "task_id": TASK,
        "row_kind": row_kind,
        "item_id": item_id,
        "labeller": "",
        "item_kind": "labelling",
        "origin": "meeting",
        "item_namespace": NS,
        "source_uri": f"doc://{item_id}",
        "revision": 3,
        "source_name": "calls",
        "set_id": item_id,
        "per_item": 0,
        "memory_id": "",
        "memory_key": "",
        "body": "",
        "state": "",
        "ts": T0,
    } | fields


def _precision(n: int, origin: str, source: str, **fields: Any) -> dict[str, Any]:
    memory_id = f"{origin}-{n:02d}"
    return _row(
        "item",
        f"p-{memory_id}",
        item_kind="precision",
        origin=origin,
        source_name=source,
        set_id=f"p-{memory_id}",
        memory_id=memory_id,
        memory_key=f"decision:{memory_id}",
        body=json.dumps({"maker": True, "owner": False, "due": False}),
        **fields,
    )


def _labelled(
    item: Mapping[str, Any], golds: Mapping[str, Sequence[ds.GoldDecision]]
) -> list[dict[str, Any]]:
    """The claim and label rows of each labeller on an item, each copying its address."""
    rows = []
    for second, (who, decisions) in enumerate(golds.items()):
        mark = {**item, "labeller": who, "state": "", "ts": T0 + timedelta(seconds=second)}
        rows.append(mark | {"row_kind": "claim", "state": "held"})
        body = ds.label_to_json(ds.Label(1, tuple(decisions)))
        rows.append(mark | {"row_kind": "label", "body": body})
    return rows


GONE = RevisionHead(0, 0, 0)


@dataclass
class World:
    rows: list[dict[str, Any]] = field(default_factory=list)
    live: dict[tuple[str, str], RevisionHead] = field(default_factory=dict)
    reviews: dict[tuple[str, str], Review] = field(default_factory=dict)
    maps: dict[tuple[str, str, int], TurnMap] = field(default_factory=dict)
    maps_read: list[tuple[str, str, int]] = field(default_factory=list)
    heads_read: list[str] = field(default_factory=list)
    mined: list[MinedOn] = field(default_factory=list)
    inserted: list[dict[str, Any]] = field(default_factory=list)
    mined_asked: list[tuple[str, list[tuple[str, str, int]]]] = field(default_factory=list)
    # The mirror whose per-item decisions a read of the namespace folds in ('' for none),
    # the per-item copies the caller's list admits, and what the report asked of each.
    mirror: str = ""
    copies: set[tuple[str, str]] = field(default_factory=set)
    # The per-item copies the check could not confirm now, and the keys of the mirror's
    # decisions whose governing item's copy it could not confirm now.
    unconfirmed: set[tuple[str, str]] = field(default_factory=set)
    unconfirmed_keys: set[str] = field(default_factory=set)
    copies_asked: list[list[tuple[str, str]]] = field(default_factory=list)
    # key -> the item in the mirror the decision the mirror stores at that key governs
    # from, which the caller is admitted to while `copies` holds it; the keys asked.
    governs: dict[str, str] = field(default_factory=dict)
    records_asked: list[list[str]] = field(default_factory=list)
    # Each review read: its refs and whether it ran as private work.
    reviews_read: list[tuple[list[tuple[str, str]], bool]] = field(default_factory=list)
    per_item_asked: list[tuple[str, list[tuple[str, str, int]]]] = field(default_factory=list)
    plans: int = 0  # the counting plans prepared
    texts_read: list[list[str]] = field(default_factory=list)
    texts: dict[tuple[str, str], str] = field(default_factory=dict)  # address -> stored text
    hidden: dict[tuple[str, str], str] = field(default_factory=dict)  # address -> hidden_json
    # address -> the revision the text read finds, when a revision landed after the heads
    text_revision: dict[tuple[str, str], int] = field(default_factory=dict)
    hidden_read: list[list[str]] = field(default_factory=list)
    sets_read: int = 0
    progress_read: int = 0
    reports_read: int = 0
    fleet: int = 0
    # The removal entries a document (by address), a sampled decision (by memory id) or a
    # mined decision's record (by key) carries, and the entries the caller does not hold:
    # the caller's read hides a row that carries one of them.
    removals: dict[str, tuple[str, ...]] = field(default_factory=dict)
    unheld: set[str] = field(default_factory=set)

    def hides(self, key: str) -> bool:
        return not self.unheld.isdisjoint(self.removals.get(key, ()))

    def add(self, *rows: dict[str, Any], revision: int | None = 3) -> None:
        """Add rows; an item's document is live at `revision` (None: gone)."""
        self.rows += rows
        for r in rows:
            if r["row_kind"] == "item" and revision is not None:
                self.live[(r["item_namespace"], r["source_uri"])] = RevisionHead(revision, 1, 100)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def require_fleet() -> None:
        w.fleet += 1

    async def latest_task(org: str, ns: str) -> dict[str, Any] | None:
        return dict(TASK_ROW) if (org, ns) == (ORG, NS) else None

    async def task(org: str, ns: str, task_id: str) -> dict[str, Any] | None:
        return await latest_task(org, ns) if task_id == TASK else None

    async def task_sets(org: str, ns: str, task_id: str) -> list[dict[str, Any]]:
        assert (org, ns, task_id) == (ORG, NS, TASK)
        w.sets_read += 1
        return [dict(r) for r in w.rows]

    async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
        w.inserted += [dict(r) for r in rows]

    async def stored_report(org: str, ns: str, task_id: str) -> dict[str, Any] | None:
        w.reports_read += 1
        reports = [r for r in w.inserted if r["row_kind"] == "report"]
        return {"body": reports[-1]["body"], "ts": reports[-1]["ts"]} if reports else None

    async def progress(org: str, ns: str, task_id: str) -> list[dict[str, Any]]:
        assert (org, ns, task_id) == (ORG, NS, TASK)
        w.progress_read += 1
        # The columns the statement reads, no others.
        return [{k: r[k] for k in app.store.PROGRESS_COLUMNS} for r in w.rows]

    async def revision_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, RevisionHead]:
        w.heads_read.append(ns)
        return {u: w.live[(ns, u)] for u in uris if (ns, u) in w.live and not w.hides(u)}

    async def reviews(org: str, refs: Iterable[tuple[str, str]]) -> dict[Any, Review]:
        refs = list(refs)
        w.reviews_read.append((refs, codes_only()))
        return {
            (ns, mid): Review("pending")
            if w.hides(mid)
            else replace(
                w.reviews.get((ns, mid), Review("pending")), carries_label=bool(w.removals.get(mid))
            )
            for ns, mid in refs
        }

    async def turn_maps_many(org: str, keys: Sequence[tuple[str, str, int]]) -> dict[Any, TurnMap]:
        w.maps_read += keys
        return {k: w.maps[k] for k in keys if k in w.maps}

    async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[Any]:
        w.texts_read.append(uris)
        return [
            SimpleNamespace(
                source_uri=u,
                revision=w.text_revision.get((ns, u), w.live.get((ns, u), GONE).revision),
                content=w.texts[(ns, u)],
                hidden_json=w.hidden.get((ns, u), ""),
                hidden_visible=[],
            )
            for u in uris
            if (ns, u) in w.texts
        ]

    async def head_columns(
        org: str, ns: str, uris: list[str], columns: Sequence[str], *, deleted: bool
    ) -> dict[str, dict[str, Any]]:
        assert set(columns) == {"revision", "hidden_json", "label_set_id", "reach_removed"}
        assert not deleted, "no text is read"
        w.hidden_read.append(uris)
        return {
            u: {
                "revision": w.live[(ns, u)].revision,
                "hidden_json": w.hidden.get((ns, u), ""),
                "label_set_id": 0,
                "reach_removed": list(w.removals.get(u, ())),
            }
            for u in uris
            if (ns, u) in w.live
        }

    async def mined_on_items(
        org: str, namespace: str, items: Sequence[tuple[str, str, int]]
    ) -> list[MinedOn]:
        w.mined_asked.append((namespace, sorted(items)))
        return [
            replace(d, carries_label=bool(w.removals.get(d.memory_key)))
            for d in w.mined
            if d.namespace == namespace and not w.hides(d.memory_key)
        ]

    async def per_item_on_items(
        org: str, collection: str, mirror: str, items: Sequence[tuple[str, str, int]], plan: Any
    ) -> decision_sample.PerItemOn:
        assert (collection, mirror, plan) == (NS, w.mirror, PLAN)
        w.per_item_asked.append((mirror, sorted(items)))
        held = [d for d in w.mined if d.namespace == mirror]
        return decision_sample.PerItemOn(
            [d for d in held if d.memory_key not in w.unconfirmed_keys],
            [d for d in held if d.memory_key in w.unconfirmed_keys],
        )

    async def item_mirror(org: str, collection: str) -> str:
        return w.mirror if collection == NS else ""

    async def counting_plan(org: str, collection: str) -> Any:
        assert collection == NS
        w.plans += 1
        return PLAN

    async def counted_copies(
        plan: Any, collection: str, copies: Sequence[tuple[str, str]]
    ) -> decision_mirror.CountedCopies:
        assert (plan, collection) == (PLAN, NS)
        w.copies_asked.append(list(copies))
        asked = frozenset(copies)
        return decision_mirror.CountedCopies(
            asked & (w.copies - w.unconfirmed), asked & w.unconfirmed
        )

    async def counted_records(
        plan: Any, org: str, collection: str, mirror: str, keys: Sequence[str]
    ) -> decision_mirror.CountedRecords:
        assert (plan, collection, mirror) == (PLAN, NS, w.mirror)
        w.records_asked.append(list(keys))
        held = [k for k in keys if k in w.governs]
        return decision_mirror.CountedRecords(
            [
                SimpleNamespace(memory_key=k)
                for k in held
                if (mirror, w.governs[k]) in w.copies - w.unconfirmed
            ],
            frozenset(k for k in held if (mirror, w.governs[k]) in w.unconfirmed),
        )

    monkeypatch.setattr(app, "require_fleet", require_fleet)
    monkeypatch.setattr(app, "naive_utc_now_ms", lambda: T0.replace(tzinfo=None))
    for name, fake in (
        ("latest_task", latest_task),
        ("task", task),
        ("task_sets", task_sets),
        ("insert_rows", insert_rows),
        ("stored_report", stored_report),
        ("progress", progress),
    ):
        monkeypatch.setattr(app.store, name, fake)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.documents, "get_many_by_uris", get_many_by_uris)
    monkeypatch.setattr(app.documents, "head_columns", head_columns)
    monkeypatch.setattr(app, "turn_maps_many", turn_maps_many)
    monkeypatch.setattr(app.decision_sample, "reviews", reviews)
    monkeypatch.setattr(app.decision_sample, "mined_on_items", mined_on_items)
    monkeypatch.setattr(app.decision_sample, "per_item_on_items", per_item_on_items)
    monkeypatch.setattr(app.decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(app.decision_mirror, "counting_plan", counting_plan)
    monkeypatch.setattr(app.decision_mirror, "counted_copies", counted_copies)
    monkeypatch.setattr(app.decision_mirror, "counted_records", counted_records)
    return w


async def test_a_fresh_task_reports_no_figure_against_the_gate_and_nothing_below(
    world: World,
) -> None:
    world.add(*(_precision(n, "meeting", "calls") for n in range(3)), _row("item", "m1"))
    before = await app.handle_decision_sample(_input("get"))
    assert (before.figures, before.below_gate, before.reported_at) == ({}, [], None)
    assert (world.progress_read, world.reports_read, world.heads_read) == (1, 1, [NS])

    out = await app.handle_decision_sample(_input("report"))
    assert world.fleet == 1
    # The get a report answers with counts from the rows and heads the report read, and
    # with the report row it wrote, not one read back.
    assert (world.sets_read, world.progress_read, world.heads_read) == (1, 1, [NS, NS])
    assert world.reports_read == 1
    assert list(out.figures) == list(RULE.origins)
    # No figure counts 30 items yet, a people figure included: every one reads too_few.
    for figs in out.figures.values():
        assert {k: f["state"] for k, f in figs.model_dump().items()} == dict.fromkeys(
            ds.FIGURE_KEYS, "too_few"
        )
    assert (out.below_gate, out.by_source) == ([], {})
    assert out.reported_at == T0
    assert out.origins["meeting"].precision_drawn == 3
    assert out.origins["meeting"].precision_reviewed == 0
    assert out.public_default_origins == list(RELEASED_DEFAULT_ORIGINS)
    [row] = world.inserted
    assert (row["row_kind"], row["item_id"], row["labeller"]) == ("report", "", "")
    assert (row["task_id"], row["expires_at"]) == (TASK, TASK_ROW["expires_at"])
    assert row["ts"] == T0.replace(tzinfo=None), "the answer gives the row's own time"


async def test_reviews_below_the_gate_raise_their_origin_and_write_only_the_report(
    world: World,
) -> None:
    meeting = [_precision(n, "meeting", "calls") for n in range(30)]
    chat = [_precision(n, "chat", "chat-room") for n in range(30)]
    gone = _precision(30, "meeting", "calls")
    world.add(*meeting, *chat)
    world.add(gone, revision=None)
    for r in meeting[:24] + chat[2:]:
        world.reviews[(NS, r["memory_id"])] = Review("correct")
    for r in chat[:2]:
        world.reviews[(NS, r["memory_id"])] = Review("correct", frozenset({"maker"}))
    for r in [*meeting[24:], gone]:
        world.reviews[(NS, r["memory_id"])] = Review("wrong")

    out = await app.handle_decision_sample(_input("report"))
    # A review stands on the decision: the one whose document is gone still counts.
    assert out.figures["meeting"].decision_precision.n == 31
    assert out.figures["meeting"].decision_precision.hits == 24
    assert out.figures["meeting"].decision_precision.state == "fail"
    assert out.figures["chat"].decision_precision.state == "pass"
    # Each mined version stated its maker: its figure counts the kept decisions alone, and
    # one a correction changed as a miss.
    maker = out.figures["meeting"].maker_precision
    assert (maker.hits, maker.n, maker.state) == (24, 24, "too_few")
    maker = out.figures["chat"].maker_precision
    assert (maker.hits, maker.n, maker.state) == (28, 30, "pass")
    assert out.below_gate == ["meeting"]
    assert out.by_source["calls"].decision_precision.state == "fail"
    assert out.by_source["chat-room"].decision_precision.state == "pass"
    assert out.origins["meeting"].precision_reviewed == 31
    assert out.origins["meeting"].left == 1
    assert [r["row_kind"] for r in world.inserted] == ["report"]
    assert json.loads(world.inserted[0]["body"])["below"] == ["meeting"]

    again = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert again.figures == out.figures and again.by_source == out.by_source
    assert (again.below_gate, again.reported_at) == (out.below_gate, out.reported_at)
    assert len(world.inserted) == 1, "a get writes nothing"


def _mirrored(world: World, governs: str = "doc://m0#src") -> dict[str, Any]:
    """A precision item first said in the per-item copy `doc://m0#src` of the namespace's
    mirror, whose decision, when the mirror stores it, governs from `governs`."""
    world.mirror = MIRROR
    item = _precision(
        0, "meeting", "calls", item_namespace=MIRROR, source_uri="doc://m0#src", per_item=1
    )
    world.add(item)
    world.governs[item["memory_key"]] = governs
    return item


def _answers(out: Any) -> tuple[Any, ...]:
    """What an answer says of the task: its progress, its figures, and what it added."""
    return (out.origins, out.figures, out.by_source, out.below_gate, out.caller_counted)


def _mirror_reads(world: World) -> list[tuple[list[tuple[str, str]], bool]]:
    """The review reads that asked for a ref in the mirror."""
    return [
        (refs, private)
        for refs, private in world.reviews_read
        if any(ns == MIRROR for ns, _ in refs)
    ]


@pytest.mark.parametrize("stored_in", ["namespace", "mirror"])
async def test_a_mirrored_precision_item_reads_its_review_where_its_decision_is_stored(
    world: World, stored_in: str
) -> None:
    """A precision item first said in a per-item copy reads its review at its memory id in
    each namespace that may store its decision: the task's, which holds one moved there
    from the mirror, and the item's mirror, which holds one mined there. Fails when the
    review that stands in either is missed in the answer of a caller whose list admits
    the copy; when it counts in the stored figures; or when a review the mirror stores
    counts, in the figures or in `precision_reviewed`, for a caller the copy's list
    refuses, or is read for that caller at all. One moved into the namespace is the
    namespace's: its review counts in `precision_reviewed` for every admin."""
    mirrored = _mirrored(world)
    if stored_in == "namespace":
        world.governs.clear()  # the mirror no longer holds it
    stored = NS if stored_in == "namespace" else MIRROR
    world.copies = set()
    unreviewed = _answers(await app.handle_decision_sample(_input("report")))
    world.copies = {(MIRROR, "doc://m0#src")}
    world.reviews[(stored, mirrored["memory_id"])] = Review("correct")

    out = await app.handle_decision_sample(_input("report"))
    assert out.figures["meeting"].decision_precision.n == 1
    assert out.figures["meeting"].decision_precision.hits == 1
    assert out.origins["meeting"].precision_reviewed == 1
    assert out.caller_counted == 1
    admitted_reads = _mirror_reads(world)

    got = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert got.origins["meeting"].precision_reviewed == 1
    assert got.figures["meeting"].decision_precision.n == 0
    assert got.by_source == {} and got.caller_counted == 0

    # A caller the item's list refuses: its answer is the stored figures, and its progress
    # leaves out a review the mirror stores, as with no review.
    world.copies = set()
    world.reviews_read.clear()
    refused = await app.handle_decision_sample(_input("report"))
    assert refused.figures["meeting"].decision_precision.n == 0
    assert refused.by_source == {} and refused.caller_counted == 0
    if stored_in == "mirror":
        assert refused.origins["meeting"].precision_reviewed == 0
        assert _answers(refused) == unreviewed
        refused_get = await app.handle_decision_sample(_input("get", task_id=TASK))
        assert refused_get.origins == unreviewed[0]
    else:
        assert refused.origins["meeting"].precision_reviewed == 1
    # The mirror's ref is asked only while it stores the decision and the lists admit the
    # caller, as private work: never for the refused caller.
    asked = [([(MIRROR, mirrored["memory_id"])], True)]
    assert admitted_reads == (asked if stored_in == "mirror" else [])
    assert _mirror_reads(world) == []


async def test_a_mirrored_decision_counts_only_while_the_item_it_governs_from_admits(
    world: World,
) -> None:
    """Fails when a report's answer or a get's progress counts the review of a decision
    the mirror stores because the copy it was first said in admits the caller, though the
    list of the item it governs from (its record's `origin_item`), which its draw and its
    listing check, refuses: the review must count as it would with no review, and must
    not be read."""
    mirrored = _mirrored(world, governs="doc://m9#src")
    world.copies = {(MIRROR, "doc://m0#src")}
    unreviewed = _answers(await app.handle_decision_sample(_input("report")))
    world.reviews[(MIRROR, mirrored["memory_id"])] = Review("correct")
    world.reviews_read.clear()

    out = await app.handle_decision_sample(_input("report"))
    assert out.origins["meeting"].precision_reviewed == 0
    assert out.figures["meeting"].decision_precision.n == 0
    assert out.caller_counted == 0
    assert _answers(out) == unreviewed
    got = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert got.origins == unreviewed[0]
    assert _mirror_reads(world) == []
    assert world.records_asked[-1] == [mirrored["memory_key"]]

    world.copies.add((MIRROR, "doc://m9#src"))  # the governing item's list admits now
    admitted = await app.handle_decision_sample(_input("report"))
    assert admitted.origins["meeting"].precision_reviewed == 1
    assert (admitted.figures["meeting"].decision_precision.n, admitted.caller_counted) == (1, 1)


# A key a narrowing leaves a decision of the namespace's own items at in the mirror: under
# a list origin's digest; the namespace key, as an earlier build's move kept it; or the
# namespace key with a scope's or a list origin's digest and an older build's digest after
# it, where that build copies a part.
_MIRROR_KEYS = {
    "under a list origin": item_key("P", "Q?", "drive/a"),
    "a plain key": decision_key("P", "Q?"),
    "after a scope's key": f"{decision_key('P', 'Q?')}~s0123abcd~{'e' * 16}",
    "after an item's key": f"{item_key('P', 'Q?', 'drive/a')}~{'e' * 16}",
}


@pytest.mark.parametrize("shape", sorted(_MIRROR_KEYS))
async def test_a_decision_narrowed_into_the_mirror_counts_only_for_a_caller_its_list_admits(
    world: World, shape: str
) -> None:
    """A decision of the namespace's own item that a narrowing moved or copied into the
    mirror with its review records reads its review there, whatever its key. Fails when
    the review is read in the namespace alone, so it reads pending for every caller, the
    key shapes no per-item read derives among them; when it counts in the stored figures,
    which count no decision the mirror stores; or when it counts or is read for a caller
    the list of the item it governs from refuses."""
    world.mirror = MIRROR
    own = {**_precision(0, "meeting", "calls"), "memory_key": _MIRROR_KEYS[shape]}
    world.add(own)
    world.governs[own["memory_key"]] = "doc://m0#src"
    world.reviews[(MIRROR, own["memory_id"])] = Review("correct")
    unreviewed = _answers(await app.handle_decision_sample(_input("report")))
    assert unreviewed[0]["meeting"].precision_reviewed == 0
    assert _mirror_reads(world) == []

    world.copies = {(MIRROR, "doc://m0#src")}
    out = await app.handle_decision_sample(_input("report"))
    assert out.origins["meeting"].precision_reviewed == 1
    assert (out.figures["meeting"].decision_precision.n, out.caller_counted) == (1, 1)
    assert _stored(world)["figures"]["meeting"]["decision_precision"]["n"] == 0
    assert _mirror_reads(world) == [([(MIRROR, own["memory_id"])], True)]
    got = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert got.origins["meeting"].precision_reviewed == 1
    assert got.figures["meeting"].decision_precision.n == 0


async def test_a_label_refused_admins_progress_leaves_out_the_review(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comparison the per-item counts rest on: an admin whose label leaves out a
    decision of the namespace reads its review as pending (`decision_sample.reviews`
    reads its row under the caller's label), so `precision_reviewed` and the figures
    leave it out, as they leave out a review the mirror stores for an admin its list
    refuses. Fails when a review counts for an admin whose label refuses its decision."""
    item = _precision(0, "meeting", "calls") | {"memory_id": "00000000-0000-4000-8000-000000000001"}
    world.add(item)
    monkeypatch.setattr(decision_sample, "reviews", READ_REVIEWS)
    head = MemoryRow(
        memory_id=item["memory_id"],
        org=ORG,
        namespace=NS,
        agent=EXTRACTOR_AGENT,
        user_id="-",
        session_id="-",
        memory_key=item["memory_key"],
        memory_type="decision",
        value={"decision": "Ship release 1"},
        confidence=1.0,
        version=1,
        pinned=False,
        created_at=T0.replace(tzinfo=None),
        expires_at=None,
        actor=f"human:{ANA}",
        reach_removed=("doc-b2",),
    )
    now = served_content_sha256(head.value)
    stored = [_review_row(item["memory_id"], 0, "confirm", now, now)]
    unheld: list[str] = []

    async def rows_by_ids(
        org: str, ids: Sequence[str], names: str, params: dict[str, Any], **_: Any
    ) -> list[MemoryRow]:
        # The store's statement finds the row by id under the names bound; the read keeps
        # it as the caller's label admits it.
        return [head] if head.memory_id in ids and NS in params["lk_n"] else []

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets, unheld={t: tuple(unheld) for t in targets or ()}
        )

    def records(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        asked = {tuple(p) for p in params["pairs"]}
        return [r for r in stored if (r["namespace"], r["mid"]) in asked]

    ch = RecordingCH().on("FROM loom.decision_reviews", records)
    monkeypatch.setattr(review_store, "_default_client", lambda: ch)
    monkeypatch.setattr(reads, "_clickhouse_rows_by_ids", rows_by_ids)
    monkeypatch.setattr(label_scope, "_loader", loader)

    held = await app.handle_decision_sample(_input("report"))
    assert held.origins["meeting"].precision_reviewed == 1
    assert held.figures["meeting"].decision_precision.n == 1

    unheld.append("doc-b2")  # the next admin holds no grant of the row's removal
    refused = await app.handle_decision_sample(_input("report"))
    assert refused.origins["meeting"].precision_reviewed == 0
    assert refused.origins["meeting"].precision_drawn == 1
    assert refused.figures["meeting"].decision_precision.n == 0


def _review_row(
    memory_id: str, n: int, action: str, before: str, after: str, *fields: str
) -> dict[str, Any]:
    """A stored review record of decision `memory_id`, as the records read answers it."""
    return {
        "namespace": NS,
        "mid": memory_id,
        "at": (T0 + timedelta(seconds=n)).replace(tzinfo=None),
        "review_id": f"r{n:02d}",
        "action": action,
        "via": "decision.review",
        "actor": f"human:{ANA}",
        "participant": 0,
        "sha256_before": before,
        "sha256_after": after,
        "fields": list(fields),
        "reason": "",
        "note": "",
        "withdraws": "",
    }


async def test_a_stored_correction_reaches_the_people_figures_through_the_review_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report folds each sampled decision's stored review records itself: a person's
    correction at the current content counts the decision as correct and each people field
    it changed, named as its record names it, as a miss of that field's figure."""
    monkeypatch.setattr(decision_sample, "reviews", READ_REVIEWS)
    items = [
        _precision(n, "meeting", "calls")
        | {"memory_id": f"00000000-0000-4000-8000-{n:012d}"}
        | {"body": json.dumps({"maker": True, "owner": True, "due": False})}
        for n in range(30)
    ]
    world.add(*items)
    heads = {
        r["memory_id"]: MemoryRow(
            memory_id=r["memory_id"],
            org=ORG,
            namespace=NS,
            agent=EXTRACTOR_AGENT,
            user_id="-",
            session_id="-",
            memory_key=r["memory_key"],
            memory_type="decision",
            value={"decision": f"Ship release {n}"},
            confidence=1.0,
            version=n + 1,
            pinned=False,
            created_at=T0.replace(tzinfo=None),
            expires_at=None,
            actor=f"human:{ANA}",
        )
        for n, r in enumerate(items)
    }
    stored = []
    for n, (memory_id, head) in enumerate(heads.items()):
        now = served_content_sha256(head.value)
        if n < 2:
            stored.append(_review_row(memory_id, n, "correct", "a" * 64, now, "owner"))
        elif n == 2:
            stored.append(_review_row(memory_id, n, "correct", "a" * 64, now, "decision_maker"))
        else:
            stored.append(_review_row(memory_id, n, "confirm", now, now))

    async def heads_by_ids(org: str, ns: str, ids: Sequence[str]) -> dict[str, MemoryRow]:
        return {i: heads[i] for i in ids if i in heads}

    def records(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        asked = {tuple(p) for p in params["pairs"]}
        return [r for r in stored if (r["namespace"], r["mid"]) in asked]

    ch = RecordingCH().on("FROM loom.decision_reviews", records)
    monkeypatch.setattr(review_store, "_default_client", lambda: ch)
    monkeypatch.setattr(decision_sample, "own_heads_by_ids", heads_by_ids)

    out = await app.handle_decision_sample(_input("report"))
    figs = out.figures["meeting"]
    counted = {k: (f.hits, f.n, f.state) for k, f in figs if k in ds.REVIEWED_KEYS}
    assert counted == {
        "decision_precision": (30, 30, "pass"),
        "maker_precision": (29, 30, "pass"),
        "owner_precision": (28, 30, "pass"),
        "due_precision": (0, 0, "too_few"),
    }
    asked = [tuple(p) for c in ch.calls for p in c.params["pairs"]]
    assert sorted(asked) == sorted((NS, i) for i in heads), "every sampled decision is read"


async def test_recall_scores_quotes_placed_in_turns_against_the_settled_gold(
    world: World,
) -> None:
    # A meeting labelled alike by two labellers: d1 in turn 3, d2 in turn 2.
    gold = [_gold("d1", support=ds.Span(3, 5, 22)), _gold("d2", support=ds.Span(2, 4, 19))]
    m1 = _row("item", "m1")
    world.add(m1)
    world.rows += _labelled(m1, {ANA: gold, BO: gold})
    world.maps[(NS, "doc://m1", 3)] = _turn_map(*TURNS)
    # A document of its own source, labelled alike: one decision of its whole text.
    plain = [_gold("g1", "f1", ds.Span(0, 10, 30))]
    f1 = _row("item", "f1", origin="document", source_name="files")
    world.add(f1)
    world.rows += _labelled(f1, {ANA: plain, BO: plain})
    # A meeting that moved past its pinned revision under its labellers' labels, and one
    # marked drifted: neither is scored.
    m2, m3 = _row("item", "m2"), _row("item", "m3", state="drifted")
    world.add(m2, revision=4)
    world.add(m3)
    world.rows += _labelled(m2, {ANA: [_gold("e1", "m2")], BO: [_gold("e1", "m2")]})
    world.rows += _labelled(m3, {ANA: [_gold("e2", "m3")], BO: [_gold("e2", "m3")]})
    # A meeting one labeller labelled: it cannot settle, so its turn map is not read.
    m4 = _row("item", "m4")
    world.add(m4)
    world.rows += _labelled(m4, {ANA: [_gold("e3", "m4")]})
    world.maps[(NS, "doc://m4", 3)] = _turn_map(*TURNS)
    # The quotes count in the revision's whole text: 41-55 is 6-20 of turn 3.
    world.mined = [
        MinedOn(NS, "decision:k1", "m-k1", ((NS, "doc://m1", 41, 55),)),
        MinedOn(NS, "decision:k2", "m-k2", ((NS, "doc://m1", 90, 95),)),  # no turn holds it
        MinedOn(NS, "decision:k3", "m-k3", ((NS, "doc://f1", 12, 20),)),
    ]

    out = await app.handle_decision_sample(_input("report"))
    assert sorted(world.maps_read) == [(NS, "doc://f1", 3), (NS, "doc://m1", 3)]
    assert world.mined_asked == [(NS, [(NS, "doc://f1", 3), (NS, "doc://m1", 3)])]
    meeting, document = out.figures["meeting"], out.figures["document"]
    assert (meeting.decision_recall.hits, meeting.decision_recall.n) == (1, 2)
    assert (document.decision_recall.hits, document.decision_recall.n) == (1, 1)
    assert meeting.decision_recall.state == "too_few"
    # One item per set: no pair of items, no lineage figure.
    assert meeting.lineage_recall.n == meeting.lineage_precision.n == 0
    assert (
        out.by_source["calls"].decision_recall.hits,
        out.by_source["calls"].decision_recall.n,
    ) == (1, 2)
    assert out.by_source["files"].decision_recall.n == 1
    assert out.below_gate == []
    assert world.texts_read == [], "the labels agree on every span: no text is read"


def _hidden(text: str, passage: str, reason: str = hidden_text.COMMENT) -> str:
    """`hidden_json` of one passage of `text`."""
    start = text.index(passage)
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(passage), reason, "", start, start + len(passage)
    )
    return hidden_text.spans_json([span], checked=True)


def test_a_revision_hides_passages_when_a_read_leaves_one_out_whoever_shows_it() -> None:
    text = "Ana ships. <!-- draft --> Bo owns it."
    assert ds.hides_passages(_hidden(text, "<!-- draft -->"))
    assert ds.hides_passages(_hidden(text, "<!-- draft -->", hidden_text.HELD))
    # A hidden slide is served, labelled; no spans, or a value that holds none, hide none.
    assert not ds.hides_passages(_hidden(text, "<!-- draft -->", "hidden_slide"))
    assert not ds.hides_passages("")
    assert not ds.hides_passages("[]")
    assert not ds.hides_passages("{not json")


async def test_a_labelled_document_with_a_hidden_passage_counts_in_no_recall_figure(
    world: World,
) -> None:
    # Two documents of one source, each labelled alike with one decision of its whole
    # text. f2 holds an HTML comment: the miner stored its quotes without offsets, so no
    # mined decision quotes it, and its gold is left out rather than counted as missed.
    for item_id in ("f1", "f2"):
        row = _row("item", item_id, origin="document", source_name="files")
        gold = [_gold("g1", item_id, ds.Span(0, 0, 9))]
        world.add(row)
        world.rows += _labelled(row, {ANA: gold, BO: gold})
    world.hidden[(NS, "doc://f2")] = _hidden("Ana ships <!-- x --> it.", "<!-- x -->")
    world.mined = [MinedOn(NS, "decision:k1", "m-k1", ((NS, "doc://f1", 0, 9),))]

    out = await app.handle_decision_sample(_input("report"))
    recall = out.figures["document"].decision_recall
    files = out.by_source["files"].decision_recall
    assert (recall.hits, recall.n) == (files.hits, files.n) == (1, 1)
    assert world.hidden_read == [["doc://f1", "doc://f2"]]
    assert world.mined_asked == [(NS, [(NS, "doc://f1", 3)])]
    assert world.texts_read == [], "the labels agree on every span: no text is read"


async def test_owner_recall_reads_a_gold_owner_from_the_text_its_span_counts(
    world: World,
) -> None:
    # A document marks its owner by characters of its whole text, read in the text a read
    # serves; a meeting marks its owner by characters of turn 2, read at the turn map's
    # offsets in the stored text with any passage a read leaves out blanked.
    doc = "Ship it. Ana owns the rollout."
    at = doc.index("Ana")
    f1 = _row("item", "f1", origin="document", source_name="files")
    m1 = _row("item", "m1")
    golds = {
        f1["item_id"]: [_gold("g1", "f1", ds.Span(0, 0, 8), owner=ds.Span(0, at, at + 3))],
        m1["item_id"]: [_gold("g2", "m1", ds.Span(2, 0, 10), owner=ds.Span(2, 4, 6))],
    }
    for row in (f1, m1):
        world.add(row)
        world.rows += _labelled(row, {ANA: golds[row["item_id"]], BO: golds[row["item_id"]]})
    meeting = "Ana: we ship.\nBo: Bo owns the plan, Ana decides it."
    world.maps[(NS, "doc://m1", 3)] = _turn_map(_turn(1, "Ana", 0, 13), _turn(2, "Bo", 14, 50))
    world.texts |= {(NS, "doc://f1"): doc, (NS, "doc://m1"): meeting}
    world.mined = [
        MinedOn(NS, "decision:k1", "m-k1", ((NS, "doc://f1", 0, 8),), owner="Ana"),
        MinedOn(NS, "decision:k2", "m-k2", ((NS, "doc://m1", 14, 24),), owner="Bo"),
    ]

    out = await app.handle_decision_sample(_input("report"))
    for origin in ("document", "meeting"):
        owner = out.figures[origin].owner_recall
        assert (owner.hits, owner.n) == (1, 1), origin
    assert sorted(u for read in world.texts_read for u in read) == ["doc://f1", "doc://m1"]


def _joined_through_a(
    world: World, a_labels: Mapping[str, Sequence[ds.GoldDecision]] | None = None, **a: Any
) -> None:
    """A set of a1, a document; b1, a meeting; and c1, a chat. b1's and c1's gold point
    `same_as` to a1's, and one mined decision quotes all three; `a` sets a1's row, and
    `a_labels` its labels by labeller, by default two of one decision alike."""
    ad = [ds.GoldDecision("ad", "a1", (ds.Span(0, 0, 9),))]
    golds = {
        "b1": [
            ds.GoldDecision(
                "bd", "b1", (ds.Span(0, 0, 9),), same_as=(ds.Pointer("a1", ds.Span(0, 0, 9)),)
            )
        ],
        "c1": [
            ds.GoldDecision(
                "cd", "c1", (ds.Span(0, 0, 9),), same_as=(ds.Pointer("a1", ds.Span(0, 0, 9)),)
            )
        ],
    }
    revision = a.pop("revision", 3)
    rows = {
        "a1": _row("item", "a1", origin="document", source_name="files", set_id="a1", **a),
        "b1": _row("item", "b1", origin="meeting", set_id="a1"),
        "c1": _row("item", "c1", origin="chat", source_name="chat-room", set_id="a1"),
    }
    for item_id, row in rows.items():
        world.add(row, revision=revision if item_id == "a1" else 3)
        labels = {ANA: ad, BO: ad} if a_labels is None else a_labels
        world.rows += _labelled(
            row, labels if item_id == "a1" else dict.fromkeys((ANA, BO), golds[item_id])
        )
    quotes = tuple((NS, f"doc://{i}", 2, 6) for i in rows)
    world.mined = [MinedOn(NS, "decision:k1", "m-k1", quotes)]


@pytest.mark.parametrize(
    "a",
    [
        pytest.param({}, id="hidden"),
        pytest.param({"state": "drifted"}, id="drifted"),
        pytest.param({"revision": None}, id="gone"),
    ],
)
async def test_an_item_left_out_still_joins_the_items_its_gold_relates(
    world: World, a: dict[str, Any]
) -> None:
    # a1 counts in no figure, hidden, drifted or gone, but its settled gold still joins
    # b1's and c1's: the one mined decision pairs with both and joins them rightly.
    _joined_through_a(world, **a)
    world.hidden[(NS, "doc://a1")] = _hidden("Ship it <!-- x --> now.", "<!-- x -->")

    out = await app.handle_decision_sample(_input("report"))
    for origin in ("meeting", "chat"):
        figs = out.figures[origin]
        assert (figs.decision_recall.hits, figs.decision_recall.n) == (1, 1), origin
        assert (figs.lineage_precision.hits, figs.lineage_precision.n) == (1, 1), origin
        assert (figs.lineage_recall.hits, figs.lineage_recall.n) == (1, 1), origin
    document = out.figures["document"]
    assert document.decision_recall.n == document.lineage_recall.n == 0
    assert world.mined_asked == [(NS, [(NS, "doc://b1", 3), (NS, "doc://c1", 3)])]


@pytest.mark.parametrize("owner", ["", "Bo"], ids=["no owner", "an owner"])
async def test_a_set_with_an_unsettled_item_left_out_counts_in_no_lineage_figure(
    world: World, owner: str
) -> None:
    # a1, hidden, holds one label: it does not settle, so the set is not complete, and
    # whether b1's and c1's gold state one decision is not known: neither counts, rather
    # than the one mined decision pairing with b1's and reading c1's as missed. A mined
    # owner asks no name of the gold it pairs with, none of it counted.
    _joined_through_a(world, a_labels={ANA: [ds.GoldDecision("ad", "a1", (ds.Span(0, 0, 9),))]})
    world.hidden[(NS, "doc://a1")] = _hidden("Ship it <!-- x --> now.", "<!-- x -->")
    world.mined = [replace(d, owner=owner) for d in world.mined]

    out = await app.handle_decision_sample(_input("report"))
    for origin in ("meeting", "chat"):
        figs = out.figures[origin]
        assert figs.lineage_precision.n == figs.lineage_recall.n == 0, origin
        assert (figs.decision_recall.hits, figs.decision_recall.n) == (0, 0), origin
        assert figs.owner_recall.n == 0, origin
    assert world.texts_read == []


async def test_a_unit_of_counted_and_unknown_gold_counts_and_names_only_the_counted(
    world: World,
) -> None:
    # A set of a2, a meeting; b2, a chat with one label; and c2, a document. a2's gold
    # points to b2, still being labelled, and to c2's, so it is unknown while c2's counts,
    # and the two form one unit. A mined decision naming Ana its owner quotes a2 and c2:
    # it pairs with both, c2's gold is recalled with its owner, and a2's counts nowhere,
    # so its owner is never read.
    ad = ds.GoldDecision(
        "ad",
        "a2",
        (ds.Span(0, 0, 9),),
        owner=ds.Span(0, 0, 3),
        same_as=(ds.Pointer("b2", ds.Span(0, 0, 9)), ds.Pointer("c2", ds.Span(0, 0, 9))),
    )
    cd = ds.GoldDecision("cd", "c2", (ds.Span(0, 0, 9),), owner=ds.Span(0, 0, 3))
    bd = ds.GoldDecision("bd", "b2", (ds.Span(0, 0, 9),))
    rows = {
        "a2": _row("item", "a2", origin="meeting", set_id="a2"),
        "b2": _row("item", "b2", origin="chat", source_name="chat-room", set_id="a2"),
        "c2": _row("item", "c2", origin="document", source_name="files", set_id="a2"),
    }
    labels = {"a2": {ANA: [ad], BO: [ad]}, "b2": {ANA: [bd]}, "c2": {ANA: [cd], BO: [cd]}}
    for item_id, row in rows.items():
        world.add(row)
        world.rows += _labelled(row, labels[item_id])
    world.texts[(NS, "doc://a2")] = world.texts[(NS, "doc://c2")] = "Ana ships it."
    quotes = tuple((NS, f"doc://{i}", 2, 6) for i in ("a2", "c2"))
    world.mined = [MinedOn(NS, "decision:k1", "m-k1", quotes, owner="Ana")]

    out = await app.handle_decision_sample(_input("report"))
    document, meeting = out.figures["document"], out.figures["meeting"]
    assert (document.decision_recall.hits, document.decision_recall.n) == (1, 1)
    assert (document.owner_recall.hits, document.owner_recall.n) == (1, 1)
    assert (meeting.decision_recall.hits, meeting.decision_recall.n) == (0, 0)
    assert meeting.owner_recall.n == 0
    assert out.figures["chat"].decision_recall.n == 0
    assert [u for uris in world.texts_read for u in uris] == ["doc://c2"]


async def test_a_settled_item_with_no_item_row_counts_in_no_figure(world: World) -> None:
    # b3's labels agree, but its item row is gone, as a privacy removal leaves a set it
    # took one item of: its gold counts nowhere, and a3 and c3, the rest of its set, count
    # in every figure, c3's gold stating a3's.
    golds = {
        "a3": _gold("ad", "a3"),
        "b3": _gold("bd", "b3"),
        "c3": ds.GoldDecision("cd", "c3", (SUPPORT,), same_as=(ds.Pointer("a3", SUPPORT),)),
    }
    for item_id, gold in golds.items():
        row = _row("item", item_id, set_id="a3")
        if item_id != "b3":
            world.add(row)
        world.rows += _labelled(row, dict.fromkeys((ANA, BO), [gold]))

    meeting = (await app.handle_decision_sample(_input("report"))).figures["meeting"]
    assert (meeting.decision_recall.hits, meeting.decision_recall.n) == (0, 2)
    assert (meeting.lineage_recall.hits, meeting.lineage_recall.n) == (0, 1)


@pytest.mark.parametrize(
    ("a", "settles"),
    [
        pytest.param({}, True, id="hidden, read at its pinned revision"),
        pytest.param({"state": "drifted"}, False, id="drifted"),
        pytest.param({"revision": None}, False, id="gone"),
    ],
)
async def test_a_hub_whose_labels_mark_its_owner_apart_settles_only_by_reading_its_names(
    world: World, a: dict[str, Any], settles: bool
) -> None:
    # a1's two labels mark its owner at the two places its served text names Ana. A hidden
    # a1 is live at its pinned revision: its names are read and it settles, so b1 and c1
    # join through it. A drifted or gone one's are not read: it never settles, and b1's
    # and c1's gold, pointing to it, count in no figure.
    stored, passage = "Ana ships it. <!-- x --> Ana owns it.", "<!-- x -->"
    hidden = _hidden(stored, passage)
    served = hidden_text.served(stored, hidden).text
    at = served.rindex("Ana")
    labels = {
        who: [ds.GoldDecision("ad", "a1", (ds.Span(0, 0, 9),), owner=ds.Span(0, start, start + 3))]
        for who, start in ((ANA, 0), (BO, at))
    }
    _joined_through_a(world, a_labels=labels, **a)
    world.texts[(NS, "doc://a1")] = stored
    world.hidden[(NS, "doc://a1")] = hidden

    out = await app.handle_decision_sample(_input("report"))
    counted = (1, 1) if settles else (0, 0)
    for origin in ("meeting", "chat"):
        figs = out.figures[origin]
        assert (figs.decision_recall.hits, figs.decision_recall.n) == counted, origin
        assert (figs.lineage_recall.hits, figs.lineage_recall.n) == counted, origin
    read = [u for uris in world.texts_read for u in uris]
    assert read == (["doc://a1"] if settles else [])


async def test_a_text_read_at_another_revision_than_the_pinned_one_reads_as_none(
    world: World,
) -> None:
    # f2's document moved to revision 4 after the heads were read at its pinned 3.
    rows = [_row("item", i, origin="document") for i in ("f1", "f2")]
    world.add(*rows)
    world.texts |= {(NS, "doc://f1"): "Ana owns it.", (NS, "doc://f2"): "Bo owns it."}
    world.text_revision[(NS, "doc://f2")] = 4
    assert await app.item_texts(ORG, rows) == {
        (NS, "doc://f1"): ds.ItemText("Ana owns it.", "Ana owns it."),
        (NS, "doc://f2"): ds.NO_TEXT,
    }


async def test_a_mined_decision_quoting_two_sets_is_judged_within_each_apart(
    world: World,
) -> None:
    # Two sets of two linked documents each, every item labelled alike, each set's pair
    # stating one decision; one mined decision quotes all four documents.
    for set_id, (a, b) in {"s1": ("a1", "a2"), "s2": ("b1", "b2")}.items():
        golds = {
            a: [
                ds.GoldDecision(
                    f"{a}d", a, (ds.Span(0, 0, 9),), same_as=(ds.Pointer(b, ds.Span(0, 0, 9)),)
                )
            ],
            b: [ds.GoldDecision(f"{b}d", b, (ds.Span(0, 0, 9),))],
        }
        for item_id, decisions in golds.items():
            item = _row("item", item_id, origin="document", set_id=set_id)
            world.add(item)
            world.rows += _labelled(item, {ANA: decisions, BO: decisions})
    quotes = tuple((NS, f"doc://{i}", 2, 6) for i in ("a1", "a2", "b1", "b2"))
    world.mined = [MinedOn(NS, "decision:k1", "m-k1", quotes)]

    out = await app.handle_decision_sample(_input("report"))
    document = out.figures["document"]
    # Each set's part of the decision pairs with that set's gold decision, so all four
    # gold decisions are found; each set's pair is joined and right, and the pairs across
    # sets are never judged.
    assert (document.decision_recall.hits, document.decision_recall.n) == (4, 4)
    assert (document.lineage_precision.hits, document.lineage_precision.n) == (2, 2)
    assert (document.lineage_recall.hits, document.lineage_recall.n) == (2, 2)


MIRROR = "policies-mirror"
# A per-item document's address in the mirror, and the item another per-item decision
# governs from, outside the task.
COPY, GOVERNING = "doc://c1#src", "doc://g1#src"


def _per_item_task(world: World, *, owners: tuple[ds.Span, ds.Span] | None = None) -> None:
    """A task of one per-item document of the namespace's mirror and one document of the
    namespace, each settled with one gold decision; the namespace's own decision states
    its document's gold. `owners`: where each labeller marks, in the per-item document,
    who carries its decision out, so a report reads its text to settle the gold."""
    world.mirror = MIRROR
    copy = _row(
        "item", "c1", origin="document", source_name="mirrored",
        item_namespace=MIRROR, source_uri=COPY, per_item=1,
    )  # fmt: skip
    own = _row("item", "m1", origin="meeting")
    world.add(copy, own)
    for item in (copy, own):
        golds = [ds.GoldDecision("d1", item["item_id"], (ds.Span(0, 0, 9),))]
        by = {ANA: golds, BO: golds}
        if owners and item is copy:
            by = {
                who: [replace(golds[0], owner=at)]
                for who, at in zip((ANA, BO), owners, strict=True)
            }
        world.rows += _labelled(item, by)
    world.mined.append(MinedOn(NS, "decision:own", "m-own", ((NS, "doc://m1", 2, 6),)))


def _stored(world: World) -> dict[str, Any]:
    """The body of the latest report row written."""
    return json.loads([r for r in world.inserted if r["row_kind"] == "report"][-1]["body"])


async def test_a_per_item_item_and_decision_count_only_in_the_answer_of_a_caller_they_admit(
    world: World,
) -> None:
    """Fails when the stored report counts a per-item document or a per-item decision, so
    that an admin whose list refuses them reads, through `get`, figures another admin's
    report counted them in; when two admins' reports store different figures; or when the
    answer of an admin whose list admits them leaves them out or does not say so."""
    _per_item_task(world, owners=(ds.Span(0, 0, 3), ds.Span(0, 8, 11)))
    world.texts[(MIRROR, COPY)] = "Ana and Ana"
    world.mined.append(MinedOn(MIRROR, "decision:k1", "m-k1", ((MIRROR, COPY, 2, 6),)))
    world.copies = {(MIRROR, COPY)}

    out = await app.handle_decision_sample(_input("report"))
    assert [u for uris in world.texts_read for u in uris] == [COPY]
    assert world.copies_asked == [[(MIRROR, COPY)]]
    assert world.per_item_asked == [(MIRROR, [(MIRROR, COPY, 3)])]
    assert world.plans == 1, "one counting plan for both checks"
    recall = out.figures["document"].decision_recall
    assert (recall.hits, recall.n) == (1, 1)
    assert (
        out.figures["meeting"].decision_recall.hits,
        out.figures["meeting"].decision_recall.n,
    ) == (1, 1)
    assert out.caller_counted == 2, "the per-item document and its decision"
    answer = out.model_dump_json()
    assert MIRROR not in answer and COPY not in answer
    stored = _stored(world)
    assert stored["figures"]["document"]["decision_recall"]["n"] == 0
    assert stored["figures"]["meeting"]["decision_recall"]["hits"] == 1
    assert "mirrored" not in stored["by_source"]

    # An admin whose list refuses the per-item document reads the stored figures alone.
    world.copies = set()
    got = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert got.figures["document"].decision_recall.n == 0
    assert got.figures["meeting"].decision_recall.n == 1
    assert got.caller_counted == 0 and "mirrored" not in got.by_source

    # That admin's own report stores the same figures, and answers them, reading none of
    # the refused document's head, turn map or text.
    world.heads_read, world.maps_read, world.texts_read = [], [], []
    again = await app.handle_decision_sample(_input("report"))
    assert _stored(world) == stored
    assert again.figures == got.figures and again.caller_counted == 0
    assert world.per_item_asked == [(MIRROR, [(MIRROR, COPY, 3)])], "no mirror read for it"
    assert world.plans == 2
    assert MIRROR not in world.heads_read
    assert [k for k in world.maps_read if k[0] == MIRROR] == []
    assert [u for uris in world.texts_read for u in uris if u == COPY] == []


@pytest.mark.parametrize("state", ["several mirrors", "another mirror"])
async def test_a_per_item_item_counts_for_no_caller_while_its_mirror_is_not_the_one_read(
    world: World, state: str
) -> None:
    """Fails when a report's answer adds a per-item document while no per-item decision of
    its mirror is read, as with several live mirrors or before every live server reads per-
    item decisions (`item_mirror` names none), or for a document drawn from another mirror
    than the one a read folds in: its gold would read as missed."""
    _per_item_task(world)
    world.copies = {(MIRROR, COPY)}
    world.mirror = "" if state == "several mirrors" else "policies-mirror-2"

    out = await app.handle_decision_sample(_input("report"))
    assert world.copies_asked == [] and world.per_item_asked == [] and world.plans == 0
    assert out.figures["document"].decision_recall.n == 0
    assert out.caller_counted == 0
    assert out.figures == (await app.handle_decision_sample(_input("get"))).figures


async def test_per_item_items_count_in_caller_counted_only_while_a_figure_counts_them(
    world: World,
) -> None:
    """Fails when `caller_counted` counts an admitted per-item document whose settled
    gold is empty, or a per-item decision that pairs with no gold: neither moves a figure,
    so the answer's figures are the stored ones and it says it added nothing."""
    world.mirror = MIRROR
    empty, missed = (
        _row(
            "item",
            f"c{n}",
            origin="document",
            source_name="mirrored",
            item_namespace=MIRROR,
            source_uri=f"doc://c{n}#src",
            per_item=1,
        )  # fmt: skip
        for n in (1, 2)
    )
    world.add(empty, missed)
    world.rows += _labelled(empty, {ANA: [], BO: []})
    golds = [ds.GoldDecision("d1", "c2", (ds.Span(0, 0, 9),))]
    world.rows += _labelled(missed, {ANA: golds, BO: golds})
    world.copies = {(MIRROR, "doc://c1#src"), (MIRROR, "doc://c2#src")}
    world.mined += [
        MinedOn(MIRROR, "decision:k1", "m-k1", ((MIRROR, "doc://c1#src", 2, 6),)),
        # Past the gold span's end: it pairs with nothing.
        MinedOn(MIRROR, "decision:k2", "m-k2", ((MIRROR, "doc://c2#src", 20, 25),)),
    ]

    out = await app.handle_decision_sample(_input("report"))
    recall = out.figures["document"].decision_recall
    assert (recall.hits, recall.n) == (0, 1)
    assert out.caller_counted == 1, "the document with gold, missed; no decision paired"

    world.mined[-1] = MinedOn(MIRROR, "decision:k2", "m-k2", ((MIRROR, "doc://c2#src", 2, 6),))
    paired = await app.handle_decision_sample(_input("report"))
    assert (paired.figures["document"].decision_recall.hits, paired.caller_counted) == (1, 2)

    world.rows = [r for r in world.rows if r["item_id"] != "c2"]
    alone = await app.handle_decision_sample(_input("report"))
    assert alone.caller_counted == 0
    stored = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert (alone.figures, alone.by_source) == (stored.figures, stored.by_source)


@pytest.mark.parametrize(
    ("label", "owner_hits", "counted"),
    [("none", 1, 1), ("held", 1, 2), ("hidden", 0, 2)],
)
async def test_a_decision_a_move_holds_in_both_stores_counts_once_as_the_namespaces(
    world: World, label: str, owner_hits: int, counted: int
) -> None:
    """A report whose checks admitted a per-item copy before a widening's switch was
    stored (no list admits it after), read while the move holds the copy's decision in
    both stores: copied into the namespace, the mirror's copy waiting for the purge. Fails
    when that decision counts twice in the answer, once from each store, or counts as the
    mirror's while the caller's read keeps the namespace's copy: its people figures would
    read the mirror's copy. The namespace's copy is the one kept, as a draw takes it,
    whether or not its record carries a label: under one the caller holds (`held`) it
    counts in `caller_counted` as the namespace's other labelled decisions do; with no
    label, `caller_counted` names the per-item document alone. A caller whose read hides
    the namespace's copy (`hidden`) is answered as if the namespace held none, so the
    mirror's copy counts. The stored figures read neither, as they count no per-item
    item."""
    world.mirror = MIRROR
    text = "Ship it. Bo owns it."
    at = text.index("Bo")
    copy = _row(
        "item", "c1", origin="document", source_name="mirrored",
        item_namespace=MIRROR, source_uri=COPY, per_item=1,
    )  # fmt: skip
    world.add(copy)
    golds = [_gold("d1", "c1", ds.Span(0, 0, 9), owner=ds.Span(0, at, at + 2))]
    world.rows += _labelled(copy, {ANA: golds, BO: golds})
    world.texts[(MIRROR, COPY)] = text
    world.copies = {(MIRROR, COPY)}
    # The move keeps the key and memory id, and the copied edge keeps the mirror's
    # document. Each copy states another owner here, so the owner figure shows which one
    # counts. `ds.match` breaks a tie by mined id, and the mirror's id sorts first: read
    # twice, the mirror's copy would pair and the namespace's be a split.
    assert f"{MIRROR}/" < f"{NS}/", "the mirror's copy pairs first when both are read"
    key, quotes = "decision:k1~0123456789abcdef", ((MIRROR, COPY, 2, 6),)
    world.mined += [
        MinedOn(NS, key, "m-k1", quotes, owner="Bo"),
        MinedOn(MIRROR, key, "m-k1", quotes, owner="Cy"),
    ]
    # The namespace's copy's record carries a label, which the caller holds or not.
    if label != "none":
        world.removals[key] = ("e1",)
    if label == "hidden":
        world.unheld = {"e1"}

    out = await app.handle_decision_sample(_input("report"))
    document = out.figures["document"]
    assert (document.decision_recall.hits, document.decision_recall.n) == (1, 1)
    assert (document.owner_recall.hits, document.owner_recall.n) == (owner_hits, 1)
    assert out.caller_counted == counted
    stored = _stored(world)
    assert stored["figures"]["document"]["decision_recall"]["n"] == 0

    # With the mirror's copy purged, the stored figures are unchanged, and so is the
    # answer of a caller whose read keeps the namespace's copy; one whose read hides it
    # reads no copy now, and its gold as missed.
    world.mined.pop()
    purged = await app.handle_decision_sample(_input("report"))
    assert _stored(world) == stored
    if label == "hidden":
        recall = purged.figures["document"].decision_recall
        assert (recall.hits, recall.n, purged.caller_counted) == (0, 1, 1)
    else:
        assert (purged.figures, purged.by_source) == (out.figures, out.by_source)
        assert purged.caller_counted == out.caller_counted


async def test_left_counts_no_per_item_item_for_any_caller(world: World) -> None:
    """Fails when `left` counts a per-item document gone from the mirror, which would tell
    an admin the item's list refuses that a document they may not know of was removed, or
    when a get reads the mirror's heads at all; or when it stops counting a document of
    the namespace that is gone."""
    world.mirror = MIRROR
    live, gone = _row("item", "m1", origin="document"), _row("item", "m2", origin="document")
    copy = _row(
        "item", "c1", origin="document", source_name="mirrored",
        item_namespace=MIRROR, source_uri=COPY, per_item=1,
    )  # fmt: skip
    world.add(live)
    world.add(gone, copy, revision=None)

    got = await app.handle_decision_sample(_input("get"))
    assert got.origins["document"].documents_drawn == 3
    assert got.origins["document"].left == 1
    assert MIRROR not in world.heads_read, "a get reads no head of a per-item item"

    # Nor for a caller the copy's list admits: its report reads the copy's head to score it.
    world.copies = {(MIRROR, COPY)}
    out = await app.handle_decision_sample(_input("report"))
    assert MIRROR in world.heads_read
    assert out.origins["document"].left == 1


@dataclass
class _Checks:
    """What the stubs of `_real_checks` saw: each read's name, namespace and whether it ran
    as private work; each plan prepared; and the plan each check of the lists was handed."""

    reads: list[tuple[str, str, bool]] = field(default_factory=list)
    plans: list[Any] = field(default_factory=list)
    checked: list[Any] = field(default_factory=list)


def _real_checks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    governing: str,
    opened: set[tuple[str, str]],
    unread: bool = False,
    fails: int = 0,
    unconfirmed: frozenset[tuple[str, str]] = frozenset(),
    moved: bool = False,
) -> _Checks:
    """The report's real checks of the per-item copies and decisions
    (`decision_mirror.counting_plan`, `counted_copies`, `decision_sample.per_item_on_items`)
    over stubbed reads: an edge of the namespace's own decision on its document and of
    the mirror's decision `decision:k1` on COPY, that decision governing from `governing`,
    a plan (its read failed when `unread`) and a check that admits the copies of `opened`
    and whose read fails at its `fails`th call (none at 0). It withholds the copies of
    `opened` that `unconfirmed` names, as `ReadPlan.confirm` withholds a copy the list
    admits past its source's recheck age that its source gave no live answer for. With
    `moved`, the namespace also holds the mirror's edge, as a move copies it: under its
    key and memory id, on the mirror's document. The check runs its own reads as private
    work (`source_documents.admitted_copies`), so what it is handed is the plan alone."""
    from server.core import per_item_scope

    seen = _Checks()
    quote = json.dumps([{"text": "ship", "char_start": 2, "char_end": 6}])
    for name, real in (
        ("mined_on_items", MINED_ON_ITEMS),
        ("per_item_on_items", PER_ITEM_ON_ITEMS),
    ):
        monkeypatch.setattr(decision_sample, name, real)
    monkeypatch.setattr(decision_mirror, "counting_plan", COUNTING_PLAN)
    monkeypatch.setattr(decision_mirror, "counted_copies", COUNTED_COPIES)
    monkeypatch.setattr(decision_mirror, "counted_records", COUNTED_RECORDS)

    async def edges_on_items(
        org: str, namespaces: Sequence[str], items: Sequence[Any]
    ) -> list[dict[str, Any]]:
        [ns] = namespaces
        seen.reads.append(("edges", ns, codes_only()))
        held = (
            [(MIRROR, COPY, "decision:k1")] if ns == MIRROR else [(NS, "doc://m1", "decision:own")]
        )
        if moved and ns == NS:
            held.append((MIRROR, COPY, "decision:k1"))
        return [
            {"namespace": ns, "memory_key": key, "memory_id": f"id-{key}", "version": 1,
             "doc_namespace": doc, "source_uri": uri, "quotes": quote}
            for doc, uri, key in held
        ]  # fmt: skip

    def record(key: str, body: dict[str, str]) -> Any:
        return SimpleNamespace(
            memory_key=key,
            record_json=json.dumps(body),
            identity=(EXTRACTOR_AGENT, "-", "-"),
            record_id=f"r-{key}",
        )

    async def own_records(org: str, ns: str, keys: list[str], **_: Any) -> list[Any]:
        seen.reads.append(("people", ns, codes_only()))
        return [record(k, {}) for k in keys]

    async def own_labels(org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        return {k: JudgedRecord(f"r-{k}", False) for k in keys}

    async def mirror_records(org: str, ns: str, keys: list[str], **_: Any) -> list[Any]:
        seen.reads.append(("records", ns, codes_only()))
        return [record(k, {"scope": "C0456", "origin_item": governing}) for k in keys]

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        seen.reads.append(("plan", namespaces[0], codes_only()))
        assert per_item_scope.current().checks_rows, "a check that counts serves nothing"
        seen.plans.append(
            SimpleNamespace(sources={("s1", MIRROR): NS}, failed=False, unread=unread)
        )
        return seen.plans[-1]

    async def admitted_copies(plan: Any, collection: str, copies: Any) -> list[Any]:
        seen.checked.append(plan)
        plan.failed = len(seen.checked) == fails
        coverage_tally.add_withheld("recheck_unavailable", set(copies) & opened & unconfirmed)
        return [
            SimpleNamespace(document={"namespace": m, "source_uri": u})
            for m, u in copies
            if (m, u) in opened - unconfirmed
        ]

    monkeypatch.setattr(decision_sample, "edges_on_items", edges_on_items)
    monkeypatch.setattr(decision_sample.records, "active_decision_records", own_records)
    monkeypatch.setattr(decision_sample.records, "judged_record_labels", own_labels)
    monkeypatch.setattr(decision_mirror, "active_decision_records", mirror_records)
    monkeypatch.setattr(decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(decision_mirror.source_access, "serves_copies", lambda names: True)
    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)
    return seen


@pytest.mark.parametrize("admitted", [False, True], ids=["refused", "admitted"])
async def test_a_per_item_decision_counts_in_an_answer_only_while_its_items_list_admits_the_caller(
    world: World, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """Through the checks themselves. Fails when a report's answer counts a decision of the
    namespace's mirror whose item's list refuses the caller, an admin included, or leaves
    out one it admits; when the stored figures count either; when a read of the mirror
    counts in the request's statements (it runs outside private work), the read plan is
    prepared more than once, a check is handed another plan, or the mirror's records are
    read more than once; or when the check marks the request or notes an item as served,
    as a read that serves them does."""
    from server.core import request_work

    _per_item_task(world)
    opened = {(MIRROR, COPY)} | ({(MIRROR, GOVERNING)} if admitted else set())
    seen = _real_checks(monkeypatch, governing=GOVERNING, opened=opened)

    with request_work.bind(request_work.RequestWork()), request_work.collect_served():
        out = await app.handle_decision_sample(_input("report"))
        assert not request_work.mirror_marked()
        assert request_work.served_items() == []
    recall = out.figures["document"].decision_recall
    assert (recall.hits, recall.n) == ((1, 1) if admitted else (0, 1))
    by_source = out.by_source["mirrored"].decision_recall
    assert (by_source.hits, by_source.n) == (recall.hits, recall.n)
    assert out.caller_counted == (2 if admitted else 1)
    assert _stored(world)["figures"]["document"]["decision_recall"]["n"] == 0
    # The namespace's own reads count as ever; every read of the mirror is private work.
    own = [r for r in seen.reads if r[0] in ("edges", "people") and r[1] == NS]
    assert own == [("edges", NS, False), ("people", NS, False)]
    mirror = [r for r in seen.reads if r not in own]
    assert sorted(mirror) == [
        ("edges", MIRROR, True),
        ("plan", NS, True),
        ("records", MIRROR, True),
    ]
    # One plan, prepared once, checks the copy and then the decision.
    assert seen.checked == [seen.plans[0], seen.plans[0]]


@pytest.mark.parametrize(
    ("unconfirmed", "recall", "counted"),
    [
        (frozenset(), (1, 1), 2),
        (frozenset({(MIRROR, COPY)}), (0, 0), 0),
        (frozenset({(MIRROR, GOVERNING)}), (0, 0), 0),
    ],
    ids=["confirmed", "copy unconfirmed", "governing item unconfirmed"],
)
async def test_a_per_item_copy_the_check_could_not_confirm_now_is_left_out_and_counted_apart(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    unconfirmed: frozenset[tuple[str, str]],
    recall: tuple[int, int],
    counted: int,
) -> None:
    """Through the checks themselves. Fails when a copy past its source's recheck age that
    its source gave no live answer for (withheld as `recheck_unavailable`) refuses the
    report, is counted as admitted, is left out with no word of it, or has its head read;
    whether it is the copy of a per-item item or of the item a per-item decision governs
    from. A per-item item that such a decision quotes is left out too, its gold read as
    neither found nor missed, though its own copy was admitted. `caller_unchecked` counts
    the item it left out; the stored report is the same in every case."""
    _per_item_task(world)
    opened = {(MIRROR, COPY), (MIRROR, GOVERNING)}
    _real_checks(monkeypatch, governing=GOVERNING, opened=opened, unconfirmed=unconfirmed)

    out = await app.handle_decision_sample(_input("report"))
    document = out.figures["document"].decision_recall
    assert (document.hits, document.n) == recall
    assert (out.caller_counted, out.caller_unchecked) == (counted, len(unconfirmed))
    assert (MIRROR in world.heads_read) is ((MIRROR, COPY) not in unconfirmed)
    assert _stored(world)["figures"]["document"]["decision_recall"]["n"] == 0
    got = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert (got.caller_counted, got.caller_unchecked) == (0, 0)


async def test_caller_unchecked_counts_the_labelling_items_a_figure_might_count(
    world: World,
) -> None:
    """Fails when `caller_unchecked` counts a labelling item no figure would count once the
    check answers, as `caller_counted` leaves it out: one whose labels settle no gold
    decision recall counts however its names read (its own copy unconfirmed, or quoted by
    a per-item decision left out unconfirmed), or a drifted one; or when it leaves out one
    with such gold, one whose labels agree only once names its unread text holds are read
    included. An item quoted by a decision left out unconfirmed is read neither as found nor
    as missed, though an admitted decision pairs with its gold."""
    world.mirror = MIRROR

    def labelling(n: int, **fields: Any) -> dict[str, Any]:
        return _row(
            "item", f"c{n}", origin="document", source_name="mirrored",
            item_namespace=MIRROR, source_uri=f"doc://c{n}#src", per_item=1, **fields,
        )  # fmt: skip

    def gold(item: str, *, at: int = 0, owner: ds.Span | None = None) -> list[ds.GoldDecision]:
        return [ds.GoldDecision("d1", item, (ds.Span(0, at, at + 9),), owner=owner)]

    empty_copy, quoted_empty, quoted_gold, gold_copy = (labelling(n) for n in (1, 2, 3, 4))
    drifted = labelling(5, state="drifted")
    named, apart = labelling(6), labelling(7)
    world.add(empty_copy, quoted_empty, quoted_gold, gold_copy, drifted, named, apart)
    for item in (empty_copy, quoted_empty):
        world.rows += _labelled(item, {ANA: [], BO: []})
    for item in (quoted_gold, gold_copy, drifted):
        world.rows += _labelled(item, {ANA: gold(item["item_id"]), BO: gold(item["item_id"])})
    # The labellers mark its owner at two spans: they agree only if both name one person.
    world.rows += _labelled(
        named, {ANA: gold("c6", owner=ds.Span(0, 0, 3)), BO: gold("c6", owner=ds.Span(0, 8, 11))}
    )
    # Their decisions share no support, so they disagree whatever the names read.
    world.rows += _labelled(apart, {ANA: gold("c7"), BO: gold("c7", at=20)})
    world.copies = {(MIRROR, f"doc://c{n}#src") for n in range(1, 8)}
    world.unconfirmed = {(MIRROR, f"doc://c{n}#src") for n in (1, 4, 5, 6, 7)}
    world.mined += [
        MinedOn(MIRROR, "decision:k2", "m-k2", ((MIRROR, "doc://c2#src", 2, 6),)),
        MinedOn(MIRROR, "decision:k3", "m-k3", ((MIRROR, "doc://c3#src", 2, 6),)),
        # Admitted, and it pairs with the quoted item's gold.
        MinedOn(MIRROR, "decision:k4", "m-k4", ((MIRROR, "doc://c3#src", 2, 6),)),
    ]
    world.unconfirmed_keys = {"decision:k2", "decision:k3"}

    out = await app.handle_decision_sample(_input("report"))
    # The quoted item with gold, the copy with gold, and the one whose names were not read.
    assert out.caller_unchecked == 3
    assert out.caller_counted == 0
    assert out.figures["document"].decision_recall.n == 0
    assert [u for uris in world.texts_read for u in uris] == []
    got = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert (got.figures, got.caller_unchecked) == (out.figures, 0)


@pytest.mark.parametrize("both", [False, True], ids=["mirror alone", "both stores"])
async def test_caller_unchecked_counts_each_precision_item_a_copy_left_unconfirmed(
    world: World, both: bool
) -> None:
    """Fails when a report's `caller_unchecked` leaves out a precision item a copy left
    unconfirmed that a figure might count once it is confirmed, or counts one no check
    left out, or one a review the report read already scores: a decision of the
    namespace's own items held in both stores, by a move, whose review the namespace
    holds. Or when the review the mirror stores of such a decision is read, or counts in
    `precision_reviewed`, as if the lists had admitted the caller. Progress counts in
    `precision_unread` the decisions whose review it left unread and on which no review it
    read stands, on a report and a get alike; a get's `caller_unchecked` is 0."""
    world.mirror = MIRROR
    pending, reviewed = (
        _precision(n, "document", "mirrored", per_item=1, item_namespace=MIRROR,
                   source_uri=f"doc://p{n}#src")
        for n in (1, 2)
    )  # fmt: skip
    # A decision of the namespace's own items that the mirror stores, governed from an
    # item whose copy went unconfirmed, with a standing review there; and one the namespace
    # stores, which no check concerns.
    moved, plain = _precision(3, "meeting", "calls"), _precision(4, "meeting", "calls")
    world.governs[moved["memory_key"]] = "doc://g3#src"
    world.add(pending, reviewed, moved, plain)
    # The namespace holds the reviewed item's decision, moved there from the mirror: its
    # review is read for every caller, but its own copy keeps it out of every figure.
    world.reviews[(NS, reviewed["memory_id"])] = Review("correct")
    world.reviews[(MIRROR, moved["memory_id"])] = Review("correct")
    if both:
        world.reviews[(NS, moved["memory_id"])] = Review("correct")
    world.copies = {(MIRROR, f"doc://{n}#src") for n in ("p1", "p2", "g3")}
    world.unconfirmed = set(world.copies)

    out = await app.handle_decision_sample(_input("report"))
    # Both per-item items, and the moved one while no review it read stands on it.
    assert out.caller_unchecked == (2 if both else 3)
    assert out.caller_counted == 0
    assert out.origins["meeting"].precision_reviewed == int(both)
    assert out.origins["meeting"].precision_unread == int(not both)
    assert out.origins["document"].precision_unread == 1, "the pending per-item item"
    got = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert (got.caller_unchecked, got.origins) == (0, out.origins)
    assert got.figures == out.figures
    assert _mirror_reads(world) == []


@pytest.mark.parametrize("reviewed", [False, True], ids=["pending", "reviewed"])
async def test_a_precision_item_whose_decision_check_went_unconfirmed_through_the_checks(
    world: World, monkeypatch: pytest.MonkeyPatch, reviewed: bool
) -> None:
    """Through the checks themselves: a decision of the namespace's own item that the
    mirror stores, whose governing item's copy is past its source's recheck age with no
    live answer. Fails when a report's `caller_unchecked`, or a get's `precision_unread`,
    leaves it out while no review the caller read stands on it, or counts it while the
    namespace's review of it stands: that review already scores it."""
    _per_item_task(world)
    own = _precision(0, "meeting", "calls")
    world.add(own)
    if reviewed:
        world.reviews[(NS, own["memory_id"])] = Review("correct")
    _real_checks(
        monkeypatch,
        governing=GOVERNING,
        opened={(MIRROR, GOVERNING)},
        unconfirmed=frozenset({(MIRROR, GOVERNING)}),
    )

    out = await app.handle_decision_sample(_input("report"))
    assert out.caller_unchecked == int(not reviewed)
    assert out.origins["meeting"].precision_unread == int(not reviewed)
    got = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert (got.caller_unchecked, got.origins) == (0, out.origins)


async def test_a_moved_decision_read_from_both_stores_counts_once_through_the_reads(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the reads themselves, for a report whose checks admitted the copy before
    the switch was stored, read while the move holds its decision in both stores. Fails
    when the namespace's read of the edges on the labelled documents, which takes the
    admitted per-item document too and so finds the edge the move copied there, and the
    mirror's read both count the decision: the answer would add it as a per-item decision
    though the namespace holds it."""
    # `ds.match` breaks a tie by mined id, and the mirror's id sorts first: read twice,
    # the mirror's copy would pair, and `caller_counted` would count it as added.
    assert f"{MIRROR}/" < f"{NS}/", "the mirror's copy pairs first when both are read"
    _per_item_task(world)
    _real_checks(
        monkeypatch, governing=GOVERNING, opened={(MIRROR, COPY), (MIRROR, GOVERNING)}, moved=True
    )

    out = await app.handle_decision_sample(_input("report"))
    recall = out.figures["document"].decision_recall
    assert (recall.hits, recall.n) == (1, 1)
    assert out.caller_counted == 1, "the per-item document alone"
    assert _stored(world)["figures"]["document"]["decision_recall"]["n"] == 0


async def test_a_moved_decision_whose_mirror_copy_went_unconfirmed_is_the_namespaces(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the reads themselves, while a move holds the decision in both stores and
    the copy of the item it governs from in the mirror could not be confirmed now. Fails
    when the mirror's unconfirmed copy of the decision leaves out the item it quotes, as if
    whether that item's gold is found were not known, or counts it in `caller_unchecked`:
    the namespace's read keeps the decision under the same key and id, and it pairs there."""
    _per_item_task(world)
    _real_checks(
        monkeypatch,
        governing=GOVERNING,
        opened={(MIRROR, COPY), (MIRROR, GOVERNING)},
        unconfirmed=frozenset({(MIRROR, GOVERNING)}),
        moved=True,
    )

    out = await app.handle_decision_sample(_input("report"))
    recall = out.figures["document"].decision_recall
    assert (recall.hits, recall.n) == (1, 1)
    assert (out.caller_counted, out.caller_unchecked) == (1, 0)
    assert _stored(world)["figures"]["document"]["decision_recall"]["n"] == 0


@pytest.mark.parametrize("action", ["report", "get"])
@pytest.mark.parametrize("where", ["plan", "copy check", "decision check"])
async def test_a_report_whose_check_failed_refuses_and_stores_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str, action: str
) -> None:
    """Fails when a report or a get whose check of the per-item copies or decisions could
    not read the access lists, when its plan was prepared or during a check, answers, or a
    report stores one, as if the lists had refused the caller: a count it did not take,
    of the figures or of the reviews `precision_reviewed` counts."""
    from server.core.errors import BackendUnavailableError

    _per_item_task(world)
    # A precision item first said in the same copy: a get checks it alone.
    world.add(
        _precision(0, "document", "calls", item_namespace=MIRROR, source_uri=COPY, per_item=1)
    )
    _real_checks(
        monkeypatch,
        governing=COPY,
        opened={(MIRROR, COPY)},
        unread=where == "plan",
        fails={"copy check": 1, "decision check": 2}.get(where, 0),
    )

    with pytest.raises(BackendUnavailableError, match="access check"):
        await app.handle_decision_sample(_input(action, task_id=TASK))
    assert world.inserted == []


@pytest.mark.parametrize("action", ["report", "get"])
async def test_a_refused_callers_statements_read_alike_whatever_the_mirror_holds_at_its_keys(
    world: World, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """The decision of a precision item of the namespace's own is checked in the mirror,
    which holds it once a narrowing moved or copied it there. Fails when, for a caller the
    list of the item that decision governs from refuses, a report's or a get's statements
    that count in `Server-Timing`, or the tag they carry, differ between a mirror that
    holds the key and one that does not."""
    from server.core.ch import current_query_tag, query_tag

    world.mirror = MIRROR
    item = _precision(0, "meeting", "calls")
    world.add(item)
    _real_checks(monkeypatch, governing=GOVERNING, opened=set())
    held: set[str] = set()
    records = decision_mirror.active_decision_records

    async def mirror_records(org: str, ns: str, keys: list[str], **kw: Any) -> list[Any]:
        return [r for r in await records(org, ns, keys, **kw) if r.memory_key in held]

    monkeypatch.setattr(decision_mirror, "active_decision_records", mirror_records)
    check = decision_mirror.source_documents.admitted_copies
    checks: list[str] = []

    async def admitted_copies(*args: Any) -> Any:
        checks.append(current_query_tag())
        return await check(*args)

    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)
    statements: list[tuple[str, bool, str]] = []

    def noted(owner: Any, name: str) -> None:
        inner = getattr(owner, name)

        async def call(*args: Any, **kw: Any) -> Any:
            statements.append((name, codes_only(), current_query_tag()))
            return await inner(*args, **kw)

        monkeypatch.setattr(owner, name, call)

    for owner, name in (
        (app.store, "task_sets"),
        (app.store, "progress"),
        (app.store, "stored_report"),
        (app.store, "insert_rows"),
        (app.documents, "revision_heads"),
        (decision_sample, "reviews"),
        (decision_mirror, "active_decision_records"),
    ):
        noted(owner, name)

    async def answered() -> list[tuple[str, str]]:
        statements.clear()
        with query_tag("knowledge.suites.decision_sample r1"):
            await app.handle_decision_sample(_input(action, task_id=TASK))
        return [(name, tag) for name, private, tag in statements if not private]

    held.add(item["memory_key"])
    there = await answered()
    # The mirror's record of the key was read and its item's list asked, as private work.
    assert ("active_decision_records", True, "knowledge.suites.decision_sample r1") in statements
    assert checks == ["knowledge.suites.decision_sample r1"]
    held.clear()
    none_there = await answered()
    assert checks == ["knowledge.suites.decision_sample r1"], "no list asked"
    assert [name for name, _ in there] == [name for name, _ in none_there]
    assert there == none_there


# --- what carries a label ---------------------------------------------------------------------

# A removal entry a document, a decision or a record carries: one admin's label condition
# holds it, another's does not, and the caller's read hides a row that carries it from the
# admin who does not.
ENTRY = "finance#1:default_label"


def _carrying_task(world: World) -> None:
    """A task whose stored figures differ by who reports, were the stored report read
    under the reporter's label condition: the set of `_joined_through_a` whose hub a1
    settles only once its names are read (its two labels mark its owner at the two places
    its text names Ana) and whose document carries ENTRY; m9, a meeting only a mined
    decision whose record carries ENTRY quotes; and two sampled decisions, p0 kept and p1,
    which carries ENTRY, marked wrong."""
    text = "Ana ships it. Ana owns it."
    labels = {
        who: [ds.GoldDecision("ad", "a1", (ds.Span(0, 0, 9),), owner=ds.Span(0, at, at + 3))]
        for who, at in ((ANA, 0), (BO, text.rindex("Ana")))
    }
    _joined_through_a(world, a_labels=labels)
    world.texts[(NS, "doc://a1")] = text
    m9 = _row("item", "m9")
    p0, p1 = (_precision(n, "meeting", "calls") for n in (0, 1))
    world.add(m9, p0, p1)
    world.rows += _labelled(m9, dict.fromkeys((ANA, BO), [_gold("d9", "m9", ds.Span(0, 0, 9))]))
    world.mined.append(MinedOn(NS, "decision:marked", "m-marked", ((NS, "doc://m9", 2, 6),)))
    world.reviews |= {
        (NS, p0["memory_id"]): Review("correct"),
        (NS, p1["memory_id"]): Review("wrong"),
    }
    world.removals |= dict.fromkeys(("doc://a1", "decision:marked", p1["memory_id"]), (ENTRY,))


def _recall(figures: Mapping[str, Any], origin: str, key: str = "decision_recall") -> Any:
    """(hits, n) of the figure `key` of `origin` in `figures`, a report body's or an
    answer's."""
    figure = figures[origin]
    figure = figure[key] if isinstance(figure, Mapping) else getattr(figure, key)
    return (figure["hits"], figure["n"]) if isinstance(figure, Mapping) else (figure.hits, figure.n)


async def test_the_stored_report_is_the_same_whichever_admin_reports(world: World) -> None:
    """Fails when the stored report counts an item, a sampled decision or a mined decision
    that carries a label, or reads a name of such an item to settle a set: an admin whose
    label condition admits them would store other figures than one whose condition leaves
    them out, and the gauge, the alert and every other admin's `get` would read whichever
    reported last, over rows some of them cannot read."""
    _carrying_task(world)

    world.unheld = {ENTRY}
    await app.handle_decision_sample(_input("report"))
    refused = _stored(world)
    world.unheld = set()
    await app.handle_decision_sample(_input("report"))
    assert _stored(world) == refused

    figures = refused["figures"]
    # a1 carries a label: it counts nowhere and, unread, never settles, so b1's and c1's
    # gold, pointing to it, count in no figure. m9's gold reads as missed: the one decision
    # quoting it carries a label. p1's review counts in no precision figure.
    assert _recall(figures, "document") == _recall(figures, "chat") == (0, 0)
    assert _recall(figures, "meeting") == (0, 1)
    assert _recall(figures, "meeting", "lineage_recall") == (0, 0)
    assert _recall(figures, "meeting", "decision_precision") == (1, 1)


async def test_an_answer_adds_what_carries_a_label_only_for_an_admin_whose_condition_admits_it(
    world: World,
) -> None:
    """Fails when a report's answer leaves out an item or a sampled decision's review that
    carries a label the caller's label condition admits, or a mined decision whose judged
    record carries one and is read by the caller, or does not count them in
    `caller_counted`; or when it adds one for an admin whose condition leaves it out, whose
    answer is the stored report's."""
    _carrying_task(world)

    out = await app.handle_decision_sample(_input("report"))
    figures = out.figures
    assert _recall(figures, "document") == _recall(figures, "chat") == (1, 1)
    assert _recall(figures, "meeting") == (2, 2)
    # b1's pairs with a1 and with c1, which a1's names settle the set to join.
    assert _recall(figures, "meeting", "lineage_recall") == (2, 2)
    assert _recall(figures, "meeting", "decision_precision") == (1, 2)
    assert out.caller_counted == 3, "a1, the decision that finds m9's gold, and p1's review"
    got = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert got.caller_counted == 0 and _recall(got.figures, "meeting") == (0, 1)

    world.unheld = {ENTRY}
    read = len(world.texts_read)
    refused = await app.handle_decision_sample(_input("report"))
    assert refused.caller_counted == 0
    assert (refused.figures, refused.by_source) == (got.figures, got.by_source)
    assert "doc://a1" not in [u for uris in world.texts_read[read:] for u in uris]


def _two_writers(
    world: World, monkeypatch: pytest.MonkeyPatch, *, labelled: str
) -> list[tuple[list[str], bool]]:
    """m9, a meeting both labellers gave one gold decision, quoted by the decision k9,
    whose key holds two active records: the extractor's, which the key is judged by, and
    another writer's. The `labelled` one ("extractor" or "other") carries ENTRY, so an
    admin who does not hold it reads the other record alone. Each read of the record the
    key is judged by is noted with its keys and whether it ran as private work."""
    from server.core.diagnostics import codes_only

    m9 = _row("item", "m9")
    world.add(m9)
    world.rows += _labelled(m9, dict.fromkeys((ANA, BO), [_gold("d9", "m9", ds.Span(0, 0, 9))]))
    monkeypatch.setattr(decision_sample, "mined_on_items", MINED_ON_ITEMS)
    quote = json.dumps([{"text": "ship", "char_start": 2, "char_end": 6}])
    judged_read: list[tuple[list[str], bool]] = []

    async def edges_on_items(
        org: str, namespaces: Sequence[str], items: Sequence[Any]
    ) -> list[dict[str, Any]]:
        return [
            {"namespace": NS, "memory_key": "decision:k9", "memory_id": "m-k9", "version": 1,
             "doc_namespace": NS, "source_uri": "doc://m9", "quotes": quote},
        ]  # fmt: skip

    def record(who: str) -> Any:
        identity = (EXTRACTOR_AGENT, "-", "-") if who == "extractor" else ("reviewer", "bo", "-")
        return SimpleNamespace(
            memory_key="decision:k9",
            record_json="{}",
            identity=identity,
            version=1,
            record_id=f"r-{who}",
        )

    async def active_decision_records(
        org: str, ns: str, keys: list[str], *, own_rows: bool = False
    ) -> list[Any]:
        assert own_rows, "the namespace's own records alone"
        return [
            record(who)
            for who in ("extractor", "other")
            if who != labelled or ENTRY not in world.unheld
        ]

    async def judged_record_labels(org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        judged_read.append((keys, codes_only()))
        return {"decision:k9": JudgedRecord("r-extractor", labelled == "extractor")}

    monkeypatch.setattr(decision_sample, "edges_on_items", edges_on_items)
    monkeypatch.setattr(decision_sample.records, "active_decision_records", active_decision_records)
    monkeypatch.setattr(decision_sample.records, "judged_record_labels", judged_record_labels)
    return judged_read


async def test_the_stored_report_judges_a_decision_by_the_extractors_record_of_its_key(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a report judges a mined decision by whichever active record of its key
    the read returns last. The extractor's record carries no label and another writer's at
    the key carries a removal: an admin who holds it reads both records, one who does not
    reads the extractor's alone, and the stored report would count the decision for the
    second and leave it out for the first."""
    _two_writers(world, monkeypatch, labelled="other")

    world.unheld = {ENTRY}
    await app.handle_decision_sample(_input("report"))
    refused = _stored(world)
    world.unheld = set()
    out = await app.handle_decision_sample(_input("report"))
    assert _stored(world) == refused
    assert _recall(refused["figures"], "meeting") == (1, 1)
    assert out.caller_counted == 0


async def test_the_stored_report_leaves_out_a_decision_whose_extractor_record_carries_a_label(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the stored report judges a mined decision by the record the reporting
    admin reads. The extractor's record carries a removal and another writer's at the key
    carries none: an admin who does not hold the removal reads the other writer's record
    alone, and would store the decision as one every admin reads, where an admin who holds
    it reads the extractor's and leaves it out. Fails too when the answer of the admin who
    reads the extractor's record does not count the decision in `caller_counted`, or when
    the other admin's answer counts it: that admin reads no record the key is judged by."""
    judged_read = _two_writers(world, monkeypatch, labelled="extractor")

    world.unheld = {ENTRY}
    refused = await app.handle_decision_sample(_input("report"))
    stored = _stored(world)
    world.unheld = set()
    held = await app.handle_decision_sample(_input("report"))
    assert _stored(world) == stored
    assert _recall(stored["figures"], "meeting") == (0, 1)
    assert (_recall(held.figures, "meeting"), held.caller_counted) == ((1, 1), 1)
    assert (_recall(refused.figures, "meeting"), refused.caller_counted) == ((0, 1), 0)
    # The same read of the key's record for both, as private work.
    assert judged_read == [(["decision:k9"], True)] * 2


async def test_an_admin_who_reads_another_writers_record_alone_is_answered_the_stored_report(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a report counts, for its caller, a mined decision through another
    writer's record at a key whose judged record carries a label the caller does not read:
    its answer and `caller_counted` would differ from the stored report's, which would tell
    the caller that a record it cannot read exists and carries a label."""
    _two_writers(world, monkeypatch, labelled="extractor")

    world.unheld = {ENTRY}
    out = await app.handle_decision_sample(_input("report"))
    got = await app.handle_decision_sample(_input("get", task_id=TASK))
    assert out.caller_counted == 0
    assert (out.figures, out.by_source, out.below_gate) == (
        got.figures,
        got.by_source,
        got.below_gate,
    )


@pytest.mark.parametrize("unread", ["removals", "shadow sets", "items", "grant", "past the bound"])
async def test_a_report_whose_label_state_could_not_be_read_refuses_and_stores_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when a report answers, or stores a report, or reads the task's rows, while the
    caller's label condition over the rows it reads rests on a read that failed (the org's
    removals, a grant): its answer would leave out what carries a label the caller reads,
    and read their gold as missed. Fails too when it refuses for state no read of it
    depends on: a report reads no derived shadow, so neither unread label sets nor an
    unchecked item list changes what it counts. An org past the removals bound reads every
    row carrying one as left out whatever is read, and is answered under that
    condition."""
    from server.auth import fail_closed
    from server.auth.namespace_labels import LabelStateUnavailable
    from server.core.label_scope import LabelScope

    _carrying_task(world)
    held = {
        "removals": {"summary_unread": True},
        "past the bound": {"summary_unread": True},
        "shadow sets": {"shadows_unread": True},
        "items": {"items_unchecked": True},
    }.get(unread, {})

    async def scope(org: str, targets: Any) -> LabelScope:
        if unread == "grant":
            fail_closed.note_answered_unverified()
        return LabelScope(targets=tuple(targets), **held)

    monkeypatch.setattr(app.label_scope, "scope", scope)
    monkeypatch.setattr(app.namespace_labels, "removals_unread", lambda org: unread == "removals")
    if unread not in ("removals", "grant"):
        out = await app.handle_decision_sample(_input("report"))
        assert out.reported_at is not None and len(world.inserted) == 1
        return
    with pytest.raises(LabelStateUnavailable):
        await app.handle_decision_sample(_input("report"))
    assert (world.inserted, world.sets_read) == ([], 0), "refused before the task's rows"


async def test_an_item_carries_no_label_only_when_its_head_read_at_its_revision_carries_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an item whose head carries a removal or a label set, or whose label
    columns were read at another revision than its head's or not at all, reads as one
    every admin reads: the stored report would count it."""
    heads = {"free": 3, "removed": 3, "set": 3, "landed": 3, "unread": 3, "moved": 4}
    columns = {
        "free": (3, 0, []),
        "removed": (3, 0, [ENTRY]),
        "set": (3, 7, []),
        "landed": (4, 0, []),  # a revision landed between the two reads
        "moved": (4, 0, []),  # moved past its pinned revision, read at its head's
    }

    async def kept_at(org: str, pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        return list(pairs)

    async def revision_heads(org: str, ns: str, uris: list[str]) -> dict[str, RevisionHead]:
        return {u: RevisionHead(heads[u[6:]], 1, 100) for u in uris if u[6:] in heads}

    async def head_columns(
        org: str, ns: str, uris: list[str], cols: Sequence[str], *, deleted: bool
    ) -> dict[str, dict[str, Any]]:
        assert {"label_set_id", "reach_removed"} <= set(cols)
        return {
            u: dict(zip(("revision", "label_set_id", "reach_removed"), columns[u[6:]], strict=True))
            for u in uris
            if u[6:] in columns
        }

    monkeypatch.setattr(app.copy_freshness, "kept_at", kept_at)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.documents, "head_columns", head_columns)
    items = [_row("item", i) for i in heads]
    _, _, carrying = await app.heads_and_hidden(ORG, [*items, _precision(1, "meeting", "calls")])
    assert carrying == {(NS, f"doc://{i}") for i in ("removed", "set", "landed", "unread")}


async def test_a_review_says_whether_its_decisions_head_carries_a_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a sampled decision's review does not say that the head the review read
    served carries a label, so the stored report would count it."""
    ids = {
        "free": "00000000-0000-4000-8000-000000000001",
        "marked": "00000000-0000-4000-8000-000000000002",
    }

    def head(memory_id: str, removed: list[str]) -> MemoryRow:
        return MemoryRow(
            memory_id=memory_id, org=ORG, namespace=NS, agent=EXTRACTOR_AGENT, user_id="-",
            session_id="-", memory_key=f"decision:{memory_id}", memory_type="decision",
            value={"decision": "Ship it"}, confidence=1.0, version=1, pinned=False,
            created_at=T0.replace(tzinfo=None), expires_at=None, actor="agent:x",
            reach_removed=removed,
        )  # fmt: skip

    async def heads_by_ids(org: str, ns: str, asked: Sequence[str]) -> dict[str, MemoryRow]:
        return {ids["free"]: head(ids["free"], []), ids["marked"]: head(ids["marked"], [ENTRY])}

    ch = RecordingCH().on("FROM loom.decision_reviews", lambda sql, params: [])
    monkeypatch.setattr(review_store, "_default_client", lambda: ch)
    monkeypatch.setattr(decision_sample, "own_heads_by_ids", heads_by_ids)
    gone = "00000000-0000-4000-8000-000000000003"
    out = await READ_REVIEWS(ORG, [(NS, ids["free"]), (NS, ids["marked"]), (NS, gone)])
    assert {mid: r.carries_label for (_, mid), r in out.items()} == {
        ids["free"]: False,
        ids["marked"]: True,
        gone: False,
    }


async def test_a_report_reads_no_head_of_the_namespaces_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a sampled decision's review, or the read of the decisions a sample names,
    takes a head the heads read by id serves from the namespace's derived shadow: a report
    reads none of the shadow's heads, so no figure turns on the shadow's label state."""
    mid = "00000000-0000-4000-8000-000000000001"
    moved = MemoryRow(
        memory_id=mid, org=ORG, namespace=shadow_of(NS), agent=EXTRACTOR_AGENT, user_id="-",
        session_id="-", memory_key=f"decision:{mid}", memory_type="decision",
        value={"decision": "Ship it"}, confidence=1.0, version=1, pinned=False,
        created_at=T0.replace(tzinfo=None), expires_at=None, actor="agent:x", label_set_id=7,
    )  # fmt: skip

    named: list[list[str]] = []

    async def stored(_org: str, ids: Any, _names: str, params: Any, **_: Any) -> list[MemoryRow]:
        named.append(params["lk_n"])
        return [moved] if moved.namespace in params["lk_n"] else []

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        shadows = {shadow_of(t): (7,) for t in targets or ()}
        return label_scope.LabelScope(targets=targets, shadows=shadows)

    ch = RecordingCH().on("FROM loom.decision_reviews", lambda sql, params: [])
    monkeypatch.setattr(review_store, "_default_client", lambda: ch)
    monkeypatch.setattr(reads, "_clickhouse_rows_by_ids", stored)
    monkeypatch.setattr(label_scope, "_loader", load)
    out = await READ_REVIEWS(ORG, [(NS, mid)])
    assert (out[(NS, mid)].outcome, out[(NS, mid)].carries_label) == ("pending", False)
    assert await decision_sample.served_decisions(ORG, NS, [(moved.memory_key, mid)]) == set()
    assert named == [[NS], [NS]]


async def test_the_record_a_key_is_judged_by_is_read_whatever_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read of the record each key is judged by takes the request's label
    condition (its statement would differ by who reports, and leave out a record the
    caller does not read), selects a record's content, answers more than one record a key
    or not the record's id, takes another order than `_active` (the extractor's record
    first, then by writer, the newest of one writer's), or reads a record carrying a
    removal or a label set as one every reader reads; under either authority."""
    from server.core import pg
    from server.memory.store import records

    async def no_scope(org: str, targets: Any) -> Any:
        raise AssertionError("the read takes no label condition")

    monkeypatch.setattr(records.label_scope, "scope", no_scope)
    rows = [
        {"memory_key": "free", "rid": "r1"},
        {"memory_key": "removed", "rid": "r2", "reach_removed": [ENTRY]},
        {"memory_key": "set", "rid": "r3", "label_set_id": 7},
    ]
    ch = RecordingCH().on("FROM loom.memory_records", lambda sql, params: rows)
    found = await records.judged_record_labels(ORG, NS, ["free", "removed", "set"], ch=ch)
    assert found == {
        "free": JudgedRecord("r1", False),
        "removed": JudgedRecord("r2", True),
        "set": JudgedRecord("r3", True),
    }
    [call] = ch.calls
    assert "record_json" not in call.sql and "LIMIT 1 BY memory_key" in call.sql
    order = " ".join(call.sql.split("ORDER BY", 1)[1].split())
    assert order.startswith(
        "memory_key, NOT (identity_agent = {agent:String} AND user_id = {user_id:String} "
        "AND session_id = {session_id:String}), identity_agent, user_id, session_id, "
        "version DESC, toString(record_id)"
    )
    assert [call.params[k] for k in ("ns", "agent", "user_id", "session_id")] == [
        NS,
        EXTRACTOR_AGENT,
        "-",
        "-",
    ]

    # Under Postgres a decision key holds one head, judged by its writer's memory row.
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        writer = {"input_namespaces": None, "label_set_id": None, "derived_from_run": None}
        return [
            {"memory_key": "free", "rid": "h1", "reach_removed": None} | writer,
            {"memory_key": "removed", "rid": "h2", "reach_removed": [ENTRY]} | writer,
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    found = await records.judged_record_labels(ORG, NS, ["free", "removed"])
    assert found == {"free": JudgedRecord("h1", False), "removed": JudgedRecord("h2", True)}
    [(sql, args)] = sent
    assert "LEFT JOIN LATERAL" in sql and "record_json" not in sql
    assert args == (ORG, NS, "decision", ["free", "removed"])


async def test_the_head_and_text_reads_bind_a_form_field_of_addresses_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2,500 sampled decisions of one namespace, each first said in a document of its own,
    # render past one form field as one list of addresses; another namespace is read apart.
    items = [
        _precision(n, "meeting", "calls", source_uri=f"https://docs.example.com/m/{n:05d}/notes")
        for n in range(2_500)
    ]
    items.append(_row("item", "x1", item_namespace="policies-mirror"))
    uris = sorted(r["source_uri"] for r in items[:-1])
    assert not ch_params.fits(uris)
    asked: list[tuple[str, list[str]]] = []

    async def revision_heads(org: str, ns: str, uris: list[str]) -> dict[str, RevisionHead]:
        asked.append((ns, uris))
        return {u: RevisionHead(3, 1, 100) for u in uris}

    async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[Any]:
        asked.append((ns, uris))
        return [
            SimpleNamespace(
                source_uri=u, revision=3, content="text", hidden_json="", hidden_visible=[]
            )
            for u in uris
        ]

    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.documents, "get_many_by_uris", get_many_by_uris)
    for read in (app.item_heads, app.item_texts):
        asked.clear()
        assert (await read(ORG, items)).keys() == {ds.item_address(r) for r in items}
        assert len([ns for ns, _ in asked if ns == NS]) > 1
        assert all(ch_params.fits(part) for _, part in asked)
        assert [u for ns, part in asked if ns == NS for u in part] == uris
        assert [part for ns, part in asked if ns != NS] == [["doc://x1"]]

    # The report's hidden-passage read of 2,500 labelled documents binds alike, beside
    # the heads of every item.
    labelled = [{**r, "item_kind": "labelling"} for r in items[:-1]]
    columns: list[tuple[str, list[str]]] = []

    async def head_columns(
        org: str, ns: str, uris: list[str], cols: Sequence[str], *, deleted: bool
    ) -> dict[str, dict[str, Any]]:
        columns.append((ns, uris))
        return {u: {"revision": 3, "hidden_json": ""} for u in uris}

    monkeypatch.setattr(app.documents, "head_columns", head_columns)
    asked.clear()
    heads, hidden, carrying = await app.heads_and_hidden(ORG, [*labelled, items[-1]])
    assert heads.keys() == {ds.item_address(r) for r in items} and hidden == carrying == set()
    assert len(columns) > 1 and all(ch_params.fits(part) for _, part in columns)
    assert [u for ns, part in columns if ns == NS for u in part] == uris
    assert [part for ns, part in columns if ns != NS] == [["doc://x1"]]


async def test_a_hidden_passage_leaves_out_only_an_item_at_its_pinned_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each labelled document is pinned at revision 3. Its head (`revision_heads`) and its
    # hidden-passage columns (`head_columns`) are read beside each other; w1's copy is
    # withheld, and p1 is a precision item.
    comment = _hidden("Ship it <!-- x --> now.", "<!-- x -->")
    heads = {"at3": 3, "clean": 3, "past": 4, "past_clean": 4, "landed": 3, "p1": 3}
    columns = {
        "at3": (3, comment),
        "clean": (3, ""),
        "past": (4, comment),
        "past_clean": (4, ""),
        "landed": (4, ""),  # a revision landed between the two reads
    }
    asked: dict[str, list[str]] = {"heads": [], "columns": []}

    async def kept_at(org: str, pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        return [p for p in pairs if p != (NS, "doc://w1")]

    async def revision_heads(org: str, ns: str, uris: list[str]) -> dict[str, RevisionHead]:
        asked["heads"] += uris
        return {u: RevisionHead(heads[u[6:]], 1, 100) for u in uris if u[6:] in heads}

    async def head_columns(
        org: str, ns: str, uris: list[str], cols: Sequence[str], *, deleted: bool
    ) -> dict[str, dict[str, Any]]:
        asked["columns"] += uris
        return {
            u: {"revision": columns[u[6:]][0], "hidden_json": columns[u[6:]][1]}
            for u in uris
            if u[6:] in columns
        }

    monkeypatch.setattr(app.copy_freshness, "kept_at", kept_at)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.documents, "head_columns", head_columns)
    labelled = [_row("item", i) for i in (*columns, "w1")]
    _, hidden, _ = await app.heads_and_hidden(ORG, [*labelled, _precision(1, "meeting", "calls")])
    assert hidden == {(NS, "doc://at3"), (NS, "doc://landed")}
    assert "doc://w1" not in asked["heads"] + asked["columns"], "a withheld copy is not read"
    assert sorted(asked["columns"]) == sorted(f"doc://{i}" for i in columns)


async def test_a_reports_names_are_read_from_the_text_a_read_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A document and a chat each hold a hidden passage, and a third document's copy is
    # withheld. A span of the whole text counts the served text, a span in a turn the
    # stored text with the passage blanked, and the withheld copy is not read.
    def hidden(text: str, passage: str, reason: str) -> str:
        start = text.index(passage)
        span = hidden_text.HiddenSpan(
            hidden_text.passage_sha256(passage), reason, "", start, start + len(passage)
        )
        return hidden_text.spans_json([span], checked=True)

    plain = "Ana ships.\n\nCy, quietly.\n\nAna owns it."
    chat = "Ana: see <!-- draft --> plan\nBo: Ana owns it."
    docs = {
        "doc://f1": (plain, hidden(plain, "Cy, quietly.", "vanish")),
        "doc://c1": (chat, hidden(chat, "<!-- draft -->", "markup_comment")),
        "doc://w1": ("Wes owns it.", ""),
    }
    read: list[str] = []

    async def kept_at(org: str, pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        return [pair for pair in pairs if pair != (NS, "doc://w1")]

    async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[Any]:
        read.extend(uris)
        return [
            SimpleNamespace(
                source_uri=u,
                revision=3,
                content=docs[u][0],
                hidden_json=docs[u][1],
                hidden_visible=[],
            )
            for u in uris
        ]

    monkeypatch.setattr(app.copy_freshness, "kept_at", kept_at)
    monkeypatch.setattr(app.documents, "get_many_by_uris", get_many_by_uris)
    maps = {"c1": _turn_map(_turn(1, "Ana", 0, 28), _turn(2, "Bo", 29, 45))}
    names = app._Names(ORG, {i: _row("item", i) for i in ("f1", "c1", "w1")}, maps)
    at = len("Ana ships.\n\n")  # the second "Ana" of the served text, "Cy," stored
    asked = [
        ("f1", ds.Span(0, at, at + 3)),
        ("c1", ds.Span(1, 9, 23)),  # the hidden comment
        ("c1", ds.Span(2, 4, 7)),
        ("w1", ds.Span(0, 0, 3)),
    ]
    await names.read(asked)
    assert sorted(read) == ["doc://c1", "doc://f1"], "a withheld copy is not read"
    assert [names(i, span) for i, span in asked] == ["Ana", " " * 14, "Ana", ""]


async def test_a_report_holds_a_bounded_number_of_texts_while_it_cuts_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the texts of every item a report compares names in are read and held at
    once: at a rule's limits one report would hold thousands of documents. Fails too when
    the reads run one after another, each a round trip of its own."""
    held: list[list[str]] = []
    running = most = 0  # the reads running now, and the most at once

    async def item_texts(org: str, rows: Iterable[Mapping[str, Any]]) -> dict:
        nonlocal running, most
        part = [str(r["item_id"]) for r in rows]
        held.append(part)
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        return {(NS, f"doc://{i}"): ds.ItemText(f"{i} owns it.", "") for i in part}

    monkeypatch.setattr(app, "NAME_TEXTS_HELD", 2)
    monkeypatch.setattr(app, "NAME_READS_AT_ONCE", 2)
    monkeypatch.setattr(app, "item_texts", item_texts)
    ids = ("d1", "d2", "d3", "d4", "d5")
    names = app._Names(ORG, {i: _row("item", i) for i in ids}, {})
    asked = [(i, ds.Span(0, 0, 2)) for i in ids] + [("d1", ds.Span(0, 3, 7))]
    await names.read(asked)
    assert held == [["d1", "d2"], ["d3", "d4"], ["d5"]], "each text is read once"
    assert most == 2, "two reads at once, never three"
    assert [names(i, span) for i, span in asked] == [*ids, "owns"]
    await names.read(asked)
    assert len(held) == 3, "a name cut once is not read again"


async def test_a_report_waits_for_the_fleet_before_reading_or_writing_the_tasks_rows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind() -> None:
        raise RuntimeError("rollout_incomplete")

    monkeypatch.setattr(app, "require_fleet", behind)
    world.add(_precision(0, "meeting", "calls"))
    with pytest.raises(RuntimeError):
        await app.handle_decision_sample(_input("report"))
    assert (world.sets_read, world.heads_read, world.mined_asked, world.inserted) == (0, [], [], [])


async def test_with_no_task_a_report_answers_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def latest_task(org: str, ns: str) -> None:
        return None

    monkeypatch.setattr(app.store, "latest_task", latest_task)
    out = await app.handle_decision_sample(_input("report"))
    assert (out.state, out.figures, world.inserted) == ("none", {}, [])
    assert out.public_default_origins == list(RELEASED_DEFAULT_ORIGINS)


# --- the mined decisions on labelled documents ----------------------------------------------


async def test_mined_decisions_on_items_keep_located_quotes_and_stated_people(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mined decision loses a located quote or a stated person, keeps a quote
    with no offsets, carries another memory id than its newest edge's, or is kept while
    the caller reads another record of its key than the one it is judged by (k3, whose
    judged record the caller does not read)."""
    from server.core.diagnostics import codes_only

    quotes = [{"text": "we ship", "char_start": 4, "char_end": 11}, {"text": "later"}]
    located = json.dumps([{"text": "ship", "char_start": 0, "char_end": 4}])
    no_offsets = json.dumps([{"text": "no offsets"}])
    # k1 holds one edge on each asked document (one per key and document, as FINAL keeps
    # them), in the read's order, at versions 2, 5 and 1: the earlier rows of k1 left the
    # first and last under other ids, and the newest edge's id is k1's.
    items = [(NS, "doc://m1", 3), (NS, "doc://m2", 3), (NS, "doc://m3", 3)]
    edges = [
        {"namespace": NS, "memory_key": "decision:k1", "memory_id": "m-old", "version": 2,
         "doc_namespace": NS, "source_uri": "doc://m1", "quotes": no_offsets},
        {"namespace": NS, "memory_key": "decision:k1", "memory_id": "m-k1", "version": 5,
         "doc_namespace": NS, "source_uri": "doc://m2", "quotes": json.dumps(quotes)},
        {"namespace": NS, "memory_key": "decision:k1", "memory_id": "m-first", "version": 1,
         "doc_namespace": NS, "source_uri": "doc://m3", "quotes": no_offsets},
        {"namespace": NS, "memory_key": "decision:k2", "memory_id": "m-k2", "version": 5,
         "doc_namespace": NS, "source_uri": "doc://m1", "quotes": no_offsets},
        {"namespace": NS, "memory_key": "decision:k3", "memory_id": "m-k3", "version": 5,
         "doc_namespace": NS, "source_uri": "doc://m1", "quotes": located},
    ]  # fmt: skip
    record = {"owner": "Bo", "owner_basis": "stated", "decision_maker": "Ana",
              "decision_maker_basis": "asserted", "due": "2027-05-01", "due_basis": "field"}  # fmt: skip
    asked: list[Any] = []

    async def edges_on_items(
        org: str, namespaces: Sequence[str], items: Sequence[Any]
    ) -> list[Any]:
        asked.append((list(namespaces), list(items)))
        return edges

    async def active_decision_records(
        org: str, ns: str, keys: list[str], *, own_rows: bool = False
    ) -> list[Any]:
        assert own_rows, "the namespace's own records alone"
        return [
            SimpleNamespace(
                memory_key=k,
                record_json=json.dumps(record),
                identity=(EXTRACTOR_AGENT, "-", "-"),
                version=1,
                record_id=f"r-{k}",
            )
            for k in keys
        ]

    async def judged_record_labels(org: str, ns: str, keys: list[str]) -> dict[str, Any]:
        assert codes_only(), "read as private work"
        asked.append((ns, keys))
        return {
            "decision:k1": JudgedRecord("r-decision:k1", True),
            "decision:k3": JudgedRecord("r-unread", False),
        }

    monkeypatch.setattr(decision_sample, "edges_on_items", edges_on_items)
    monkeypatch.setattr(decision_sample.records, "active_decision_records", active_decision_records)
    monkeypatch.setattr(decision_sample.records, "judged_record_labels", judged_record_labels)
    found = await decision_sample.mined_on_items(ORG, NS, items)
    assert asked == [
        ([NS], items),
        (NS, ["decision:k1", "decision:k3"]),
    ]
    [k1] = found
    assert (k1.namespace, k1.memory_key, k1.quotes, k1.memory_id) == (
        NS,
        "decision:k1",
        ((NS, "doc://m2", 4, 11),),
        "m-k1",
    )
    # Asserted is not stated: the maker is left out.
    assert (k1.maker, k1.owner, str(k1.due)) == ("", "Bo", "2027-05-01")
    assert k1.carries_label, "the extractor's record carries a label: a stored report leaves it out"


def test_not_held_drops_the_mirror_decisions_the_namespace_holds_under_their_key_and_id() -> None:
    """Fails when a mirror decision the namespace's read keeps under the same key and
    memory id is kept, or when one is dropped for its key alone: another memory id at the
    key is another incarnation, which the draw keeps apart too."""
    quotes = ((MIRROR, COPY, 2, 6),)
    own = [MinedOn(NS, "decision:k1", "m-k1", quotes)]
    moved = MinedOn(MIRROR, "decision:k1", "m-k1", quotes)
    other = MinedOn(MIRROR, "decision:k2", "m-k2", quotes)
    earlier = MinedOn(MIRROR, "decision:k1", "m-old", quotes)
    assert decision_sample.not_held(own, [moved, other]) == [other]
    assert decision_sample.not_held(own, [earlier]) == [earlier], "another incarnation"
    assert decision_sample.not_held([], [moved, other]) == [moved, other]


async def test_the_edge_read_binds_a_form_field_of_items_at_a_time() -> None:
    # 2,500 labelled documents render past one form field as one list of items.
    items = [(NS, f"https://docs.example.com/m/{n:05d}/notes", 3) for n in range(2_500)]
    assert not ch_params.fits(items)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"source_uri": uri} for _, uri, _ in params["items"]]

    ch = RecordingCH().on("FROM loom.decision_sources", answer)
    rows = await sample_store.edges_on_items(ORG, [NS], items, ch=ch)
    assert len(ch.calls) > 1
    assert all(ch_params.fits(c.params["items"]) for c in ch.calls)
    assert [i for c in ch.calls for i in c.params["items"]] == items
    assert [r["source_uri"] for r in rows] == [uri for _, uri, _ in items]


# --- the gauge ------------------------------------------------------------------------------


def test_the_probe_counts_namespaces_below_the_gate_per_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, Any]] = []

    class _Client:
        def query(self, sql: str, parameters: Any = None, **_: Any) -> SimpleNamespace:
            sent.append((sql, parameters))
            return SimpleNamespace(result_rows=[("meeting", 2)])

    monkeypatch.setattr(otel_probes, "_probe_client", _Client)
    got = otel_probes._probe_decision_strata()
    assert got == {
        "decision_strata_below_gate": [
            (2.0 if o == "meeting" else 0.0, {"origin": o}) for o in ds.STRATUM_ORIGINS
        ]
    }
    [(sql, parameters)] = sent
    assert parameters == {"origins": list(ds.STRATUM_ORIGINS)}
    assert otel_probes.DECISION_STRATA_BELOW in sql


def test_the_runbooks_first_query_is_the_listing_the_probe_counts() -> None:
    page = (Path(__file__).parents[2] / "docs" / "operations" / "alerts.md").read_text()
    section = page.split("\n## LoomDecisionQualityBelowGate\n", 1)[1]
    first = section.split("```sql", 1)[1].split("```", 1)[0]
    assert otel_probes.DECISION_STRATA_BELOW.strip() in first
