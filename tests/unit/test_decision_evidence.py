"""The evidence check of `decision.record`: which turns a reference reads, and when a
people field counts as stated by them. The document reads and the model are stubbed."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pytest

from server.core import request_work
from server.knowledge.domain.discussion import Turn, TurnMap
from server.llm import customer
from server.memory.api.models_decision import EvidenceRef
from server.memory.app import decision_evidence
from server.memory.domain import decision_extract as dx
from server.observability import degradations
from tests.unit.llm_fake import ScriptedLLM

NS = "team"
URI = "meeting:weekly"
LINES = (
    "Ana Ruiz: Let us ship the new pipeline.",
    "Bob Lee: Agreed, Ana Ruiz owns the rollout and it is done by April 2.",
    "Ana Ruiz: Fine by me.",
    "Bob Lee: Next item.",
)


def _turns() -> tuple[str, tuple[Turn, ...]]:
    text, turns, start = "", [], 0
    for i, line in enumerate(LINES, start=1):
        speaker = line.partition(":")[0]
        offset = (i - 1) * 40_000
        turns.append(
            Turn(i, speaker, -1, offset, offset + 20_000, None, start, start + len(line), "", None)
        )
        text += line + "\n"
        start += len(line) + 1
    return text, tuple(turns)


TEXT, TURNS = _turns()


def test_a_turn_reference_reads_the_turn_and_one_either_side() -> None:
    assert [t.turn_id for t in dx.evidence_turns(TURNS, turn=2, offset_ms=None)] == [1, 2, 3]
    assert [t.turn_id for t in dx.evidence_turns(TURNS, turn=1, offset_ms=None)] == [1, 2]
    # A turn past the last reads none, not the last turn beside it.
    assert dx.evidence_turns(TURNS, turn=len(TURNS) + 1, offset_ms=None) == []


def _turn(i: int, start: int, words: str, offset_ms: int | None = None, file: int = 0) -> Turn:
    end = None if offset_ms is None else offset_ms + 20_000
    speaker = words.partition(":")[0]
    return Turn(i, speaker, -1, offset_ms, end, None, start, start + len(words), "", None, file)


def test_a_long_neighbour_never_pushes_the_named_turn_out_of_the_window() -> None:
    """Fails when the window is cut from its start, so a previous turn of the window's
    whole bound leaves the named turn unread: the named turn keeps its words first, then
    the nearest turns fill what is left, each cut at its end."""
    before = "Cy Ode: " + "log line " * 800
    named = "Bob Lee: Ana Ruiz owns the rollout."
    after = "Ana Ruiz: " + "fine " * 400
    text = "\n".join((before, named, after))
    turns = (
        _turn(1, 0, before),
        _turn(2, len(before) + 1, named),
        _turn(3, len(before) + len(named) + 2, after),
    )
    window = dx.evidence_window(text, turns, turn=2, offset_ms=None)
    assert named in window.text and len(window.text) <= dx.EVIDENCE_WINDOW_CHARS + 2
    first, second, third = window.text.split("\n")
    assert (second, before.startswith(first), after.startswith(third)) == (named, True, True)
    assert len(first) + len(second) + len(third) == dx.EVIDENCE_WINDOW_CHARS
    assert window.speakers == {"Cy Ode", "Bob Lee", "Ana Ruiz"}


def test_an_offset_window_keeps_the_turns_said_across_the_offset_first() -> None:
    """Fails when a meeting stopped and restarted, whose files each play from 0:00, has
    the window cut to its earliest turns: the turns said across the offset, in each file,
    keep their words before a turn said further from it."""
    far = "Cy Ode: " + "earlier " * 900
    one = "Bob Lee: Ana Ruiz owns the rollout."
    two = "Ana Ruiz: I own it, done by April 2."
    text = "\n".join((far, one, two))
    turns = (
        _turn(1, 0, far, offset_ms=72_000, file=1),
        _turn(2, len(far) + 1, one, offset_ms=95_000, file=1),
        _turn(3, len(far) + len(one) + 2, two, offset_ms=90_000, file=2),
    )
    window = dx.evidence_window(text, turns, turn=None, offset_ms=100_000)
    assert one in window.text and two in window.text
    assert (
        window.text.endswith(f"{one}\n{two}") and len(window.text) <= dx.EVIDENCE_WINDOW_CHARS + 2
    )


def test_an_offset_reference_reads_the_turns_said_within_its_reach() -> None:
    # Turns span [0, 20s], [40s, 60s], [80s, 100s], [120s, 140s].
    assert [t.turn_id for t in dx.evidence_turns(TURNS, turn=None, offset_ms=70_000)] == [2, 3]
    assert [t.turn_id for t in dx.evidence_turns(TURNS, turn=None, offset_ms=175_000)] == []
    chat = tuple(Turn(1, "Ana", -1, None, None, None, 0, 4, "", None) for _ in range(1))
    assert dx.evidence_turns(chat, turn=None, offset_ms=0) == []


@pytest.mark.parametrize(
    ("turn", "offset_ms", "valid"),
    [(1, None, True), (None, 0, True), (None, None, False), (1, 0, False)],
)
def test_a_reference_names_a_turn_or_an_offset(
    turn: int | None, offset_ms: int | None, valid: bool
) -> None:
    body: dict[str, Any] = {"source_uri": URI, "turn": turn, "offset_ms": offset_ms}
    if valid:
        EvidenceRef(**body)
        return
    with pytest.raises(ValueError, match="evidence_ref_invalid|names `turn` or `offset_ms`"):
        EvidenceRef(**body)


@dataclass
class _Docs:
    """The documents a namespace serves: `served` maps namespace -> uris with a live head,
    each carrying the removals of `removed` and the label set `label_sets` names for its
    namespace. The request's label scope holds every removal but those of `unheld`, and
    reads the label sets of `shadows` (shadow -> sets). `turn_reads` keeps the namespaces
    whose turn maps were read."""

    served: dict[str, set[str]]
    fail: bool = False
    removed: tuple[str, ...] = ()
    unheld: tuple[str, ...] = ()
    shadows: dict[str, tuple[int, ...]] = field(default_factory=dict)
    label_sets: dict[str, int] = field(default_factory=dict)
    turn_reads: list[str] = field(default_factory=list)
    # The org's model-call switch: off, on, or an error its read raises.
    switched_off: bool | BaseException = False


@pytest.fixture
def docs(monkeypatch: pytest.MonkeyPatch) -> _Docs:
    """The store answers `_Docs`: the label scope and the heads' label columns are stubbed
    under `source_claims.served_documents`, which chooses the head served."""
    from server.core import label_scope
    from server.knowledge.app import discussion_reads
    from server.knowledge.store import documents as documents_repo

    world = _Docs({NS: {URI}, "other": {URI}, "acl-0123456789abcdef01234567": {URI}})

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *(n for n in names if n != "secret")]

    async def scope(org: str, targets: list[str]) -> label_scope.LabelScope:
        unheld = dict.fromkeys(targets, world.unheld) if world.unheld else {}
        return label_scope.LabelScope(tuple(targets), unheld=unheld, shadows=world.shadows)

    async def head_reach(org: str, namespace: str, uris: list[str], **_: Any) -> dict[str, Any]:
        if world.fail:
            raise ConnectionError("store")
        row = {
            "namespace": namespace,
            "version": 7,
            "revision": 3,
            "label_set_id": world.label_sets.get(namespace, 0),
            "reach_removed": list(world.removed),
        }
        live = world.served.get(namespace, set())
        return {u: {**row, "source_uri": u} for u in uris if u in live}

    async def turn_maps(org: str, namespace: str, pairs: list[tuple[str, int]]) -> dict:
        world.turn_reads.append(namespace)
        tm = TurnMap("meeting", "meeting", None, "turn", None, "", "", (), TURNS, (), False)
        return {p: tm for p in pairs}

    async def turn_texts(org: str, namespace: str, pairs: list[tuple[str, int]]) -> dict:
        return {p: TEXT for p in pairs}

    def personal(auth: Any, org: str, namespace: str) -> str:
        if namespace == "@me":
            raise ValueError("no personal collection")
        return namespace

    async def switched_off(org: str) -> bool:
        if isinstance(world.switched_off, BaseException):
            raise world.switched_off
        return world.switched_off

    monkeypatch.setattr(customer, "switched_off", switched_off)
    monkeypatch.setattr(decision_evidence, "readable_subset", readable)
    monkeypatch.setattr(decision_evidence, "personal_namespace", personal)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(documents_repo, "head_reach", head_reach)
    monkeypatch.setattr(discussion_reads, "turn_maps", turn_maps)
    monkeypatch.setattr(discussion_reads, "turn_texts", turn_texts)
    return world


def _llm(monkeypatch: pytest.MonkeyPatch, *replies: str | BaseException) -> ScriptedLLM:
    llm = ScriptedLLM(list(replies))
    monkeypatch.setattr("server.llm.client.get_llm_client", lambda: llm)
    return llm


def _reply(**quotes: str) -> str:
    import json

    return json.dumps({"fields": [{"field": f, "quote": q} for f, q in quotes.items()]})


def _check(
    fields: dict[str, str | date], *refs: EvidenceRef, served: set[str] | None = None
) -> tuple[decision_evidence.EvidenceVerdicts, list[str]]:
    """The verdicts and the `degraded` notes of one check; `served` collects the namespaces
    it notes as the request's reads."""

    async def run() -> tuple[decision_evidence.EvidenceVerdicts, list[str]]:
        with degradations.scoped(), request_work.collect_served() as noted:
            verdicts = await decision_evidence.check("o", NS, list(refs), fields)
            if served is not None:
                served.update(noted.namespaces)
            return verdicts, degradations.current()

    return asyncio.run(run())


REF = EvidenceRef(source_uri=URI, turn=2)


def _served_reads(
    fields: dict[str, str | date], ref: EvidenceRef
) -> tuple[decision_evidence.EvidenceVerdicts, list[str], request_work.Served]:
    async def run() -> tuple[decision_evidence.EvidenceVerdicts, list[str], request_work.Served]:
        with degradations.scoped(), request_work.collect_served() as noted:
            verdicts = await decision_evidence.check("o", NS, [ref], fields)
            return verdicts, degradations.current(), noted

    return asyncio.run(run())


def test_a_located_quote_that_names_the_value_states_the_field(docs, monkeypatch) -> None:
    llm = _llm(
        monkeypatch,
        _reply(owner="Ana Ruiz owns the rollout", due="it is done by April 2"),
    )
    served: set[str] = set()
    verdicts, notes = _check({"owner": "Ana Ruiz", "due": date(2031, 4, 2)}, REF, served=served)
    assert verdicts.supported == {"owner", "due"} and not verdicts.unread and notes == []
    (call,) = llm.calls
    assert "Bob Lee: Agreed" in call.user and '"value": "2031-04-02"' in call.user
    assert call.max_tokens == decision_evidence.llm_max_tokens("decision_evidence")
    # The turns the model was sent are a read the run's record holds.
    assert served == {NS}


def test_a_quote_of_the_bare_value_states_nothing(docs, monkeypatch) -> None:
    """Fails when the model's quote of the name or the date alone, found in the turns,
    counts as words that state the field."""
    _llm(monkeypatch, _reply(owner="Ana Ruiz", due="April 2"))
    verdicts, _ = _check({"owner": "Ana Ruiz", "due": date(2031, 4, 2)}, REF)
    assert verdicts.supported == frozenset() and not verdicts.unread


def test_a_quote_not_in_the_turns_or_naming_another_states_nothing(docs, monkeypatch) -> None:
    _llm(monkeypatch, _reply(owner="Carol owns the rollout", decision_maker="Next item"))
    verdicts, notes = _check({"owner": "Carol", "decision_maker": "Bob Lee"}, REF)
    assert verdicts.supported == frozenset() and not verdicts.unread and notes == []


@pytest.mark.parametrize(
    "ref",
    [
        EvidenceRef(namespace="secret", source_uri=URI, turn=2),
        EvidenceRef(namespace="acl-0123456789abcdef01234567", source_uri=URI, turn=2),
        EvidenceRef(namespace="crs-0123456789abcdef01234567", source_uri=URI, turn=2),
        EvidenceRef(namespace="@me", source_uri=URI, turn=2),
        EvidenceRef(source_uri="meeting:gone", turn=2),
        EvidenceRef(source_uri=URI, turn=40),
        EvidenceRef(source_uri=URI, turn=len(LINES) + 1),
    ],
    ids=[
        "unreadable-namespace",
        "mirror-named",
        "code-store",
        "no-personal",
        "gone",
        "no-such-turn",
        "past-the-last-turn",
    ],
)
def test_a_reference_that_reads_no_turn_states_nothing_with_no_call(
    docs, monkeypatch, ref: EvidenceRef
) -> None:
    docs.served["crs-0123456789abcdef01234567"] = {URI}
    llm = _llm(monkeypatch)
    served: set[str] = set()
    verdicts, notes = _check({"owner": "Ana Ruiz"}, ref, served=served)
    assert verdicts == decision_evidence.EvidenceVerdicts() and notes == []
    assert llm.calls == [] and served == set()


def test_a_namespace_whose_read_check_could_not_run_notes_the_evidence_unread(
    docs, monkeypatch
) -> None:
    """Fails when a namespace whose read check could not run (an authz store outage) is
    dropped as a refused one is: the caller may read it, so its evidence goes unread, with
    the note and no model call, rather than ignored unsaid."""
    from server.auth import fail_closed

    async def outage(org: str, namespace: str, names: list[str]) -> list[str]:
        fail_closed.note_unreadable()
        return [namespace]

    monkeypatch.setattr(decision_evidence, "readable_subset", outage)
    llm = _llm(monkeypatch)
    ref = EvidenceRef(namespace="other", source_uri=URI, turn=2)
    verdicts, notes = _check({"owner": "Ana Ruiz"}, REF, ref)
    assert verdicts.unread and notes == ["decision_evidence: unread"] and llm.calls == []


def test_a_reference_in_another_readable_namespace_is_read(docs, monkeypatch) -> None:
    _llm(monkeypatch, _reply(owner="Ana Ruiz owns the rollout"))
    served: set[str] = set()
    verdicts, _ = _check(
        {"owner": "Ana Ruiz"}, EvidenceRef(namespace="other", source_uri=URI, turn=2), served=served
    )
    assert verdicts.supported == {"owner"}
    # The call's own namespace stays in the record beside the one read.
    assert served == {NS, "other"}


def test_a_reference_to_the_personal_collection_reads_it(docs, monkeypatch) -> None:
    """Fails when `@me` is grouped as sent, so the personal collection the read resolves
    it to is never read and the reference supports nothing."""
    docs.served["personal-ana"] = {URI}
    monkeypatch.setattr(
        decision_evidence,
        "personal_namespace",
        lambda auth, org, ns: "personal-ana" if ns == "@me" else ns,
    )
    _llm(monkeypatch, _reply(owner="Ana Ruiz owns the rollout"))
    served: set[str] = set()
    verdicts, _ = _check(
        {"owner": "Ana Ruiz"}, EvidenceRef(namespace="@me", source_uri=URI, turn=2), served=served
    )
    assert verdicts.supported == {"owner"} and served == {NS, "personal-ana"}


def test_a_head_the_label_scope_does_not_admit_is_never_read(docs, monkeypatch) -> None:
    """Fails when the namespace's own document is read past the request's label scope: a
    head carrying a removal the request does not hold, which `knowledge.get` does not
    serve, has its turns read, sent to the model or noted as a read."""
    docs.removed = docs.unheld = ("hr#2:r",)
    llm = _llm(monkeypatch)
    verdicts, notes, noted = _served_reads({"owner": "Ana Ruiz"}, REF)
    assert verdicts == decision_evidence.EvidenceVerdicts() and notes == []
    assert docs.turn_reads == [] and llm.calls == []
    assert (noted.namespaces, noted.removals, noted.fallback_targets) == (set(), set(), set())


def test_a_labelled_head_is_noted_with_its_label_columns(docs, monkeypatch) -> None:
    """Fails when a document whose turns the model is sent is noted without the removals
    its row carries, so the run's record falls back to its namespace's."""
    docs.removed = ("hr#2:r",)
    _llm(monkeypatch, _reply(owner="Ana Ruiz owns the rollout"))
    ref = EvidenceRef(namespace="other", source_uri=URI, turn=2)
    verdicts, _, noted = _served_reads({"owner": "Ana Ruiz"}, ref)
    assert verdicts.supported == {"owner"} and noted.namespaces == {NS, "other"}
    # The call's own namespace, noted without a row, keeps its fallback; the row read
    # adds its removal instead.
    assert (noted.removals, noted.fallback_targets) == ({"hr#2"}, {NS})


def test_a_document_in_the_derived_shadow_the_scope_reads_is_read_there(docs, monkeypatch) -> None:
    """Fails when a labelled document the caller may read, which the namespace holds in its
    derived shadow, is never found, or its turns are read under another name."""
    from server.core import naming

    shadow = naming.shadow_of(NS)
    docs.served = {NS: set(), shadow: {URI}}
    docs.shadows, docs.label_sets = {shadow: (5,)}, {shadow: 5}
    _llm(monkeypatch, _reply(owner="Ana Ruiz owns the rollout"))
    verdicts, _, noted = _served_reads({"owner": "Ana Ruiz"}, REF)
    assert verdicts.supported == {"owner"} and docs.turn_reads == [shadow]
    assert noted.label_sets == {(shadow, 5)} and noted.namespaces == {NS}


MIRROR = "acl-0123456789abcdef01234567"
SOURCE = "s1"
COPY = f"{URI}#{SOURCE}"


@dataclass
class _Plan:
    """A mirror read plan as `source_access.prepare` answers it."""

    marked: bool = True
    failed: bool = False
    unread: bool = False
    discovery_sources: dict[tuple[str, str], str] | None = None


@pytest.fixture
def mirror(docs: _Docs, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`other` holds no document of its own at URI; its mirror holds a copy, admitted while
    `admits` holds it. `asked` keeps each admission check's pairs."""
    from datetime import datetime

    from server.knowledge.app import source_access, source_documents

    docs.served["other"] = set()
    world: dict[str, Any] = {"admits": True, "plan": _Plan(), "asked": []}

    async def prepare(org: str, namespaces: list[str]) -> _Plan:
        plan = world["plan"]
        plan.discovery_sources = {(MIRROR, SOURCE): "other", (MIRROR, "s2"): "elsewhere"}
        if plan.marked:
            request_work.mark_mirrored()  # as a plan with a mirrored source marks the request
        return plan

    async def admitted_copies(plan: _Plan, namespace: str, copies: list) -> list:
        world["asked"].append((namespace, copies))
        doc = {
            "namespace": MIRROR,
            "source_uri": COPY,
            "revision": 3,
            "version": 9,
            "ingested_at": datetime(2031, 4, 1),
        }
        return [type("A", (), {"document": doc})()] if world["admits"] else []

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_documents, "admitted_copies", admitted_copies)
    return world


MIRRORED = EvidenceRef(namespace="other", source_uri=URI, turn=2)


def test_an_admitted_mirrored_copy_is_read_and_noted_as_a_served_item(
    docs, mirror, monkeypatch
) -> None:
    """Fails when a document the namespace holds only in a mirror is never read, so a
    mirrored meeting can never state a field, or when the copy read is not noted as a
    served item for the run's record."""
    from server.core.label_scope import ItemRef

    _llm(monkeypatch, _reply(owner="Ana Ruiz owns the rollout"))
    verdicts, notes, noted = _served_reads({"owner": "Ana Ruiz"}, MIRRORED)
    assert verdicts.supported == {"owner"} and notes == []
    # Only the copies of the sources registered on the namespace are checked.
    assert mirror["asked"] == [("other", [(MIRROR, COPY)])]
    assert noted.items == {ItemRef(MIRROR, COPY)} and noted.namespaces == {NS, MIRROR}


def test_a_mirrored_copy_is_read_and_sent_to_the_model_as_private_work(
    docs, mirror, monkeypatch
) -> None:
    """Fails when a mirrored copy's turns are read outside private work or without
    sequential consistency, where a lagging replica can answer the copy at another revision
    than its admission read, or when the model call of a request that planned a mirror read
    is not private work, so its spans and logs are kept as ordinary work."""
    from server.core import ch
    from server.core.diagnostics import codes_only
    from server.knowledge.app import discussion_reads

    reads: dict[str, tuple[bool, bool]] = {}
    turn_maps = discussion_reads.turn_maps

    async def scoped_maps(org: str, namespace: str, pairs: list[tuple[str, int]]) -> dict:
        reads[namespace] = (codes_only(), ch.sequential_reads_active())
        return await turn_maps(org, namespace, pairs)

    monkeypatch.setattr(discussion_reads, "turn_maps", scoped_maps)
    llm = _llm(monkeypatch, *[_reply(owner="Ana Ruiz owns the rollout")] * 2)
    private_calls: list[bool] = []
    complete = llm.complete

    async def noted_complete(*a: Any, **k: Any) -> Any:
        private_calls.append(codes_only())
        return await complete(*a, **k)

    monkeypatch.setattr(llm, "complete", noted_complete)

    async def run(*refs: EvidenceRef) -> decision_evidence.EvidenceVerdicts:
        request_work.begin()
        with degradations.scoped(), request_work.collect_served():
            return await decision_evidence.check("o", NS, list(refs), {"owner": "Ana Ruiz"})

    assert asyncio.run(run(REF)).supported == {"owner"}
    assert reads == {NS: (False, False)} and private_calls == [False]
    assert asyncio.run(run(REF, MIRRORED)).supported == {"owner"}
    assert reads == {NS: (False, False), MIRROR: (True, True)} and private_calls == [False, True]


def test_a_mirrored_copy_the_list_does_not_admit_states_nothing(docs, mirror, monkeypatch) -> None:
    """Fails when a copy the caller's access list does not admit is read, or named in the
    run's record, or sent to the model."""
    mirror["admits"] = False
    llm = _llm(monkeypatch)
    verdicts, notes, noted = _served_reads({"owner": "Ana Ruiz"}, MIRRORED)
    assert verdicts == decision_evidence.EvidenceVerdicts() and notes == []
    assert llm.calls == [] and noted.items == set() and noted.namespaces == set()


def test_a_mirror_admission_that_could_not_be_checked_notes_the_evidence_unread(
    docs, mirror, monkeypatch
) -> None:
    mirror["plan"] = _Plan(failed=True)
    llm = _llm(monkeypatch)
    verdicts, notes, noted = _served_reads({"owner": "Ana Ruiz"}, MIRRORED)
    assert verdicts.unread and notes == ["decision_evidence: unread"] and llm.calls == []
    assert noted.items == set()


def test_a_namespace_with_no_mirrored_source_checks_no_copy(docs, mirror, monkeypatch) -> None:
    mirror["plan"] = _Plan(marked=False)
    llm = _llm(monkeypatch)
    verdicts, notes, _ = _served_reads({"owner": "Ana Ruiz"}, MIRRORED)
    assert verdicts == decision_evidence.EvidenceVerdicts() and notes == []
    assert llm.calls == [] and mirror["asked"] == []


@pytest.mark.parametrize("ref", [REF, MIRRORED], ids=["own", "mirrored"])
def test_a_label_condition_that_could_not_verify_marks_a_turn_read_the_servers(
    docs, mirror, monkeypatch, ref: EvidenceRef
) -> None:
    """Fails when a mirrored copy's turns, read as private work, drop the mark of the label
    condition the read applies when it rests on a grant that could not be read
    (`label_scope.kept_rows` notes it): the request's ledger row counts it as the server's
    failure, as for a document the namespace holds itself."""
    from server.auth import fail_closed
    from server.knowledge.app import discussion_reads

    turn_texts = discussion_reads.turn_texts

    async def unverified_texts(org: str, namespace: str, pairs: list[tuple[str, int]]) -> dict:
        fail_closed.note_answered_unverified()
        return await turn_texts(org, namespace, pairs)

    monkeypatch.setattr(discussion_reads, "turn_texts", unverified_texts)
    _llm(monkeypatch, _reply(owner="Ana Ruiz owns the rollout"))
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        verdicts, _, _ = _served_reads({"owner": "Ana Ruiz"}, ref)
    assert verdicts.supported == {"owner"} and bag.answered_unverified


@pytest.mark.parametrize(
    "reply",
    [TimeoutError("provider"), ConnectionError("provider"), "not json", '{"claims": []}'],
    ids=["timeout", "failed", "unreadable", "other-shape"],
)
def test_a_failed_call_states_nothing_and_notes_the_evidence_unread(
    docs, monkeypatch, reply: str | BaseException
) -> None:
    _llm(monkeypatch, reply)
    verdicts, notes = _check({"owner": "Ana Ruiz"}, REF)
    assert verdicts.supported == frozenset() and verdicts.unread and not verdicts.calls_off
    assert notes == ["decision_evidence: unread"]


def test_a_call_the_org_switched_off_notes_why(docs, monkeypatch) -> None:
    """Fails when a call the org's model-call switch refused reads as one to send again."""
    _llm(monkeypatch, customer.ModelCallsDisabled("model calls are switched off"))
    verdicts, notes = _check({"owner": "Ana Ruiz"}, REF)
    assert verdicts.unread and verdicts.calls_off and verdicts.supported == frozenset()
    assert notes == ["decision_evidence: unread"]


@pytest.mark.parametrize("off", ["deployment", "org"])
def test_calls_switched_off_read_nothing_and_note_why(
    docs, monkeypatch, caplog: pytest.LogCaptureFixture, off: str
) -> None:
    """Fails when, under LOOM_LLM_PROVIDER=none or with the org's model calls switched off,
    the check reads a document, notes a read, reads as one to send again, or warns of a
    state an operator or an org admin configured."""
    from server.settings import settings

    if off == "deployment":
        monkeypatch.setattr(settings, "llm_provider", "none")
    else:
        docs.switched_off = True
    llm = _llm(monkeypatch)
    served: set[str] = set()
    with caplog.at_level(logging.DEBUG, logger=decision_evidence.log.name):
        verdicts, notes = _check({"owner": "Ana Ruiz"}, REF, served=served)
    assert verdicts == decision_evidence.EvidenceVerdicts(unread=True, calls_off=True)
    assert notes == ["decision_evidence: unread"]
    assert docs.turn_reads == [] and served == set() and llm.calls == []
    assert [r.levelno for r in caplog.records if r.name == decision_evidence.log.name] == [
        logging.DEBUG
    ]


def test_a_switch_that_cannot_be_read_reads_nothing_and_fails_the_check(
    docs, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the check reads a document past a switch it could not read, tells the
    caller model calls are off rather than to send the evidence again, or logs no warning."""
    docs.switched_off = customer.SwitchUnread("the model-call switch could not be read")
    llm = _llm(monkeypatch)
    with caplog.at_level(logging.DEBUG, logger=decision_evidence.log.name):
        verdicts, notes = _check({"owner": "Ana Ruiz"}, REF)
    assert verdicts == decision_evidence.EvidenceVerdicts(unread=True)
    assert notes == ["decision_evidence: unread"]
    assert docs.turn_reads == [] and llm.calls == []
    assert [r.levelno for r in caplog.records if r.name == decision_evidence.log.name] == [
        logging.WARNING
    ]


def test_a_call_past_the_deadline_states_nothing(docs, monkeypatch) -> None:
    class Slow:
        async def complete(self, *a: Any, **k: Any) -> Any:
            await asyncio.sleep(5)

    monkeypatch.setattr("server.llm.client.get_llm_client", lambda: Slow())
    monkeypatch.setattr(decision_evidence, "EVIDENCE_CHECK_TIMEOUT_S", 0.01)
    verdicts, notes = _check({"owner": "Ana Ruiz"}, REF)
    assert verdicts.unread and notes == ["decision_evidence: unread"]


def test_a_failed_read_states_nothing_and_notes_the_evidence_unread(docs, monkeypatch) -> None:
    docs.fail = True
    llm = _llm(monkeypatch)
    verdicts, notes = _check({"owner": "Ana Ruiz"}, REF)
    assert verdicts.unread and notes == ["decision_evidence: unread"] and llm.calls == []
