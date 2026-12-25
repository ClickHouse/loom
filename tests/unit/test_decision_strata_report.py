"""knowledge.suites.decision_sample action=report without ClickHouse: the figures of each
half and their gate, quote offsets made relative to a turn, the people a settlement or a
figure names, the stored body, and the report over an in-memory task that reads as
`FINAL` does: reviews scored per origin and per source, labelled documents scored
against their settled gold, one report row written and read back by `get`, and the
gauge probe of the reports below the gate."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS
from server.knowledge.api.models_decision_strata import (
    DecisionSampleInput,
    OriginFigures,
    SourceFigures,
)
from server.knowledge.app import decision_strata as app
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.store.documents import RevisionHead
from server.memory.app import decision_sample
from server.memory.app.decision_sample import MinedOn, Review
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.review_state import ReviewRecord
from server.observability import otel_probes

ORG, NS, TASK = "acme", "policies", "t1"
T0 = datetime(2027, 4, 1, tzinfo=UTC)
ANA, BO, CY = "ana@example.com", "bo@example.com", "cy@example.com"


def _reviewed(
    outcome: ds.ReviewOutcome = "correct",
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


# --- the precision half ---------------------------------------------------------------------


def test_precision_counts_the_reviewed_decisions_and_the_people_a_review_can_correct() -> None:
    reviewed = [
        _reviewed(stated={"owner", "maker"}),
        _reviewed(stated={"owner"}, corrected={"owner"}),
        _reviewed("wrong", stated={"owner"}),  # a wrong decision says nothing of its people
        _reviewed("pending", stated={"owner"}),  # nor does one nobody reviewed
        _reviewed(origin="chat", source="chat-room"),
        _reviewed(origin="elsewhere"),  # no origin of the stratum
    ]
    figs = ds.precision_figures(reviewed, checked={"owner"})
    assert list(figs) == list(ds.STRATUM_ORIGINS)
    assert list(figs["meeting"]) == list(ds.REVIEWED_KEYS)
    meeting = {k: (f.hits, f.n) for k, f in figs["meeting"].items()}
    assert meeting == {
        "decision_precision": (2, 3),
        "maker_precision": (0, 0),  # outside `checked`: no review can correct it
        "owner_precision": (1, 2),
        "due_precision": (0, 0),
    }
    assert (figs["chat"]["decision_precision"].hits, figs["chat"]["decision_precision"].n) == (
        1,
        1,
    )
    unchecked = ds.precision_figures(reviewed, checked=decision_sample.CHECKED_PEOPLE)
    assert all(unchecked[o][k].n == 0 for o in unchecked for k in ds.PEOPLE_PRECISION.values())


def test_a_figure_over_fewer_than_the_alert_minimum_reads_too_few_and_raises_nothing() -> None:
    few = ds.precision_figures([_reviewed("wrong")] * (ds.ALERT_MIN_N - 1), checked=())
    figs = ds.report_figures(few, _nothing(), _nothing(), ("meeting", "chat"))
    assert list(figs) == ["meeting", "chat"]
    assert list(figs["meeting"]) == list(ds.FIGURE_KEYS)
    assert figs["meeting"]["decision_precision"].n == ds.ALERT_MIN_N - 1
    # Recall over no gold reads too_few as well, never fail: a fresh task raises nothing.
    assert {f.state for o in figs.values() for f in o.values()} == {"too_few"}
    assert ds.below_gate(figs) == []


def test_each_figure_comes_from_the_half_that_measures_it() -> None:
    reviewed = ds.precision_figures(
        [_reviewed()] * 24 + [_reviewed("wrong")] * 6 + [_reviewed(origin="chat")] * 30,
        checked=(),
    )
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
    def correct(review_id: str, before: str, after: str, *fields: str) -> ReviewRecord:
        return ReviewRecord(
            review_id, "m1", "correct", "decision.review", f"human:{ANA}", T0, False,
            before, after, fields,
        )  # fmt: skip

    records = [
        correct("r1", "a", "b", "owner", "outcome"),
        correct("r2", "b", "c", "due"),
        correct("r3", "a", "x", "decision_maker"),  # a correction the content moved past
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
    # Both cues of turn 3 in one quote: one span of the turn, as a label marks it.
    assert ds.revision_span(TURNS, 41, 75) == ds.Span(3, 6, 40)
    assert ds.revision_span(TURNS, 15, 20) == ds.Span(2, 0, 5)
    assert ds.revision_span(TURNS, 70, 120) == ds.Span(3, 35, 45), "clipped at its turn's end"
    assert ds.revision_span(None, 12, 30) == ds.Span(0, 12, 30), "a document's whole text"
    gapped = (_turn(1, "Ana", 0, 10), _turn(2, "Bo", 20, 30))
    assert ds.revision_span(gapped, 12, 18) is None, "no turn holds its start"
    assert ds.revision_span(TURNS, 90, 95) is None
    assert ds.revision_span(TURNS, 5, 5) is None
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


def _claim(who: str, second: int) -> ds.ClaimRow:
    return ds.ClaimRow(who, True, T0 + timedelta(seconds=second))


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
    claims = [_claim(ANA, 0), _claim(BO, 1), _claim(CY, 2)]
    labels = {
        "m1": {ANA: ds.Label(1, (_gold("d1"),)), BO: ds.Label(1, ())},
        "m2": {ANA: ds.Label(1, (_gold("d2", "m2"),)), BO: ds.Label(1, (_gold("y", "m2"),))},
        "m3": {ANA: ds.Label(1, (_gold("d3", "m3"),))},  # one label: not settled
    }
    adjudicated = (_gold("z", "m1"),)
    adjudications = {"m1": {CY: ds.Label(1, adjudicated)}}
    settled = ds.settled_set(claims, labels, adjudications, person=lambda i, s: "")
    assert settled == {"m1": adjudicated, "m2": labels["m2"][ANA].decisions}
    # Without the dispute the third holds no seat, and their adjudication counts nothing.
    calm = {k: v for k, v in labels.items() if k != "m1"}
    assert ds.settled_set(claims, calm, adjudications, person=lambda i, s: "") == {
        "m2": labels["m2"][ANA].decisions
    }


def test_the_people_a_figure_names_are_those_of_paired_decisions_stating_them() -> None:
    item = ds.label_item("m1", origin="meeting", set_id="m1", scope=NS, turns=TURNS, text_chars=0)
    items = {"m1": item}
    gold = [_gold("d1", owner=ds.Span(2, 0, 2)), _gold("d2", ds.Span(1, 0, 5), owner=ds.Span(1))]
    mined = [
        ds.MinedDecision("k1", "meeting", (("m1", ds.Span(3, 2, 9)),), owner="Bo"),
        ds.MinedDecision("k2", "meeting", (("m1", ds.Span(1, 0, 3)),)),  # states no owner
    ]
    m = ds.match(items, gold, mined)
    assert ds.figure_people(items, gold, mined, m) == {("m1", ds.Span(2, 0, 2))}


# --- the stored body ------------------------------------------------------------------------


def test_a_report_body_holds_every_figure_and_reads_back_as_the_wire_models() -> None:
    reviewed = ds.precision_figures([_reviewed()] * 30, checked=())
    figs = ds.report_figures(reviewed, _nothing(), _nothing(), ("meeting",))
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


@dataclass
class World:
    rows: list[dict[str, Any]] = field(default_factory=list)
    live: dict[tuple[str, str], RevisionHead] = field(default_factory=dict)
    reviews: dict[tuple[str, str], Review] = field(default_factory=dict)
    maps: dict[tuple[str, str, int], TurnMap] = field(default_factory=dict)
    mined: list[MinedOn] = field(default_factory=list)
    inserted: list[dict[str, Any]] = field(default_factory=list)
    mined_asked: list[tuple[list[str], list[tuple[str, str, int]]]] = field(default_factory=list)
    texts_read: list[list[str]] = field(default_factory=list)
    fleet: int = 0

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
        return [dict(r) for r in w.rows]

    async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
        w.inserted += [dict(r) for r in rows]

    async def stored_report(org: str, ns: str, task_id: str) -> dict[str, Any] | None:
        reports = [r for r in w.inserted if r["row_kind"] == "report"]
        return {"body": reports[-1]["body"], "ts": T0.replace(tzinfo=None)} if reports else None

    async def progress(org: str, ns: str, task_id: str) -> list[dict[str, Any]]:
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for r in w.rows:
            if r["row_kind"] != "item":
                continue
            g = groups.setdefault(
                (r["origin"], r["item_namespace"]),
                {
                    "origin": r["origin"],
                    "item_namespace": r["item_namespace"],
                    "precision_drawn": 0,
                    "documents_drawn": 0,
                    "linked_drawn": 0,
                    "uris": [],
                    "memory_ids": [],
                },
            )
            g["uris"].append(r["source_uri"])
            if r["item_kind"] == "precision":
                g["precision_drawn"] += 1
                g["memory_ids"].append(r["memory_id"])
            else:
                g["documents_drawn"] += 1
        return list(groups.values())

    async def marks(org: str, ns: str, task_id: str) -> list[dict[str, Any]]:
        return []

    async def revision_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, RevisionHead]:
        return {u: w.live[(ns, u)] for u in uris if (ns, u) in w.live}

    async def reviews(org: str, refs: Iterable[tuple[str, str]]) -> dict[Any, Review]:
        return {ref: w.reviews.get(ref, Review("pending")) for ref in refs}

    async def review_outcomes(org: str, refs: Iterable[tuple[str, str]]) -> dict[Any, str]:
        return {ref: r.outcome for ref, r in (await reviews(org, refs)).items()}

    async def turn_maps_many(org: str, keys: Sequence[tuple[str, str, int]]) -> dict[Any, TurnMap]:
        return {k: w.maps[k] for k in keys if k in w.maps}

    async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[Any]:
        w.texts_read.append(uris)
        return []

    async def mined_on_items(
        org: str, namespaces: Sequence[str], items: Sequence[tuple[str, str, int]]
    ) -> list[MinedOn]:
        w.mined_asked.append((list(namespaces), sorted(items)))
        return list(w.mined)

    monkeypatch.setattr(app, "require_fleet", require_fleet)
    for name, fake in (
        ("latest_task", latest_task),
        ("task", task),
        ("task_sets", task_sets),
        ("insert_rows", insert_rows),
        ("stored_report", stored_report),
        ("progress", progress),
        ("marks", marks),
    ):
        monkeypatch.setattr(app.store, name, fake)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.documents, "get_many_by_uris", get_many_by_uris)
    monkeypatch.setattr(app, "turn_maps_many", turn_maps_many)
    monkeypatch.setattr(app.decision_sample, "reviews", reviews)
    monkeypatch.setattr(app.decision_sample, "review_outcomes", review_outcomes)
    monkeypatch.setattr(app.decision_sample, "mined_on_items", mined_on_items)
    return w


async def test_a_fresh_task_reports_every_figure_too_few_and_nothing_below(world: World) -> None:
    world.add(*(_precision(n, "meeting", "calls") for n in range(3)), _row("item", "m1"))
    before = await app.handle_decision_sample(_input("get"))
    assert (before.figures, before.below_gate, before.reported_at) == ({}, [], None)

    out = await app.handle_decision_sample(_input("report"))
    assert world.fleet == 1
    assert list(out.figures) == list(RULE.origins)
    states = {f["state"] for o in out.figures.values() for f in o.model_dump().values()}
    assert states == {"too_few"}
    assert (out.below_gate, out.by_source) == ([], {})
    assert out.reported_at == T0
    assert out.origins["meeting"].precision_drawn == 3
    assert out.origins["meeting"].precision_reviewed == 0
    assert out.public_default_origins == list(RELEASED_DEFAULT_ORIGINS)
    [row] = world.inserted
    assert (row["row_kind"], row["item_id"], row["labeller"]) == ("report", "", "")
    assert (row["task_id"], row["expires_at"]) == (TASK, TASK_ROW["expires_at"])


async def test_reviews_below_the_gate_raise_their_origin_and_write_only_the_report(
    world: World,
) -> None:
    meeting = [_precision(n, "meeting", "calls") for n in range(30)]
    chat = [_precision(n, "chat", "chat-room") for n in range(30)]
    gone = _precision(30, "meeting", "calls")
    world.add(*meeting, *chat)
    world.add(gone, revision=None)
    for r in meeting[:24] + chat:
        world.reviews[(NS, r["memory_id"])] = Review("correct")
    for r in [*meeting[24:], gone]:
        world.reviews[(NS, r["memory_id"])] = Review("wrong")

    out = await app.handle_decision_sample(_input("report"))
    # The decision whose document is gone counts in no figure.
    assert out.figures["meeting"].decision_precision.n == 30
    assert out.figures["meeting"].decision_precision.hits == 24
    assert out.figures["meeting"].decision_precision.state == "fail"
    assert out.figures["chat"].decision_precision.state == "pass"
    # Each mined version stated its maker, which no review can correct: nothing counted.
    assert out.figures["meeting"].maker_precision.n == 0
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
    # The quotes count in the revision's whole text: 41-55 is 6-20 of turn 3.
    world.mined = [
        MinedOn(NS, "decision:k1", ((NS, "doc://m1", 41, 55),)),
        MinedOn(NS, "decision:k2", ((NS, "doc://m1", 90, 95),)),  # no turn holds it
        MinedOn(NS, "decision:k3", ((NS, "doc://f1", 12, 20),)),
    ]

    out = await app.handle_decision_sample(_input("report"))
    assert world.mined_asked == [([NS], [(NS, "doc://f1", 3), (NS, "doc://m1", 3)])]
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


async def test_lineage_judges_a_mined_decision_only_within_one_set(world: World) -> None:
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
    world.mined = [MinedOn(NS, "decision:k1", quotes)]

    out = await app.handle_decision_sample(_input("report"))
    document = out.figures["document"]
    # Each set's pair is joined and right; the pairs across sets are never judged.
    assert (document.lineage_precision.hits, document.lineage_precision.n) == (2, 2)
    assert (document.lineage_recall.hits, document.lineage_recall.n) == (2, 2)


async def test_a_report_waits_for_the_fleet_before_any_statement(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind() -> None:
        raise RuntimeError("rollout_incomplete")

    monkeypatch.setattr(app, "require_fleet", behind)
    world.add(_precision(0, "meeting", "calls"))
    with pytest.raises(RuntimeError):
        await app.handle_decision_sample(_input("report"))
    assert world.inserted == [] and world.mined_asked == []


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
    quotes = [{"text": "we ship", "char_start": 4, "char_end": 11}, {"text": "later"}]
    edges = [
        {"namespace": NS, "memory_key": "decision:k1", "doc_namespace": NS,
         "source_uri": "doc://m1", "quotes": json.dumps(quotes)},
        {"namespace": NS, "memory_key": "decision:k2", "doc_namespace": NS,
         "source_uri": "doc://m1", "quotes": json.dumps([{"text": "no offsets"}])},
    ]  # fmt: skip
    record = {"owner": "Bo", "owner_basis": "stated", "decision_maker": "Ana",
              "decision_maker_basis": "asserted", "due": "2027-05-01", "due_basis": "field"}  # fmt: skip
    asked: list[Any] = []

    async def edges_on_items(
        org: str, namespaces: Sequence[str], items: Sequence[Any]
    ) -> list[Any]:
        asked.append((list(namespaces), list(items)))
        return edges

    async def active_decision_records(org: str, ns: str, keys: list[str]) -> list[Any]:
        return [
            SimpleNamespace(
                memory_key=k, record_json=json.dumps(record), identity=(EXTRACTOR_AGENT, "-", "-")
            )
            for k in keys
        ]

    monkeypatch.setattr(decision_sample, "edges_on_items", edges_on_items)
    monkeypatch.setattr(decision_sample.records, "active_decision_records", active_decision_records)
    found = await decision_sample.mined_on_items(ORG, [NS], [(NS, "doc://m1", 3)])
    assert asked == [([NS], [(NS, "doc://m1", 3)])]
    [k1] = found
    assert (k1.namespace, k1.memory_key, k1.quotes) == (
        NS,
        "decision:k1",
        ((NS, "doc://m1", 4, 11),),
    )
    # Asserted is not stated: the maker is left out.
    assert (k1.maker, k1.owner, str(k1.due)) == ("", "Bo", "2027-05-01")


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
    assert "row_kind = 'report'" in sql and "state = 'open'" in sql
    assert "uniqExact(org, namespace)" in sql
