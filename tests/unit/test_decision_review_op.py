"""decision.review (`server.memory.app.decision_review.handle_decision_review`): a person
confirms a decision or withdraws their own confirmation, under the decision's review
lease, deciding on the head and records read under it; a meeting's participant confirms
with read access; a refusal or an error never names an email."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.auth import fail_closed, reach
from server.auth.context import set_current_auth
from server.core import label_scope, naming, pg, request_work
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.naming import shadow_of
from server.core.principals import HUMAN_PREFIX
from server.knowledge.app.discussion_reads import ItemFacts
from server.memory.api.models_decision import DecisionReviewInput, DecisionReviewOutput
from server.memory.app import decision_review as dr
from server.memory.app import verify as mv
from server.memory.app.decision_trust import ActiveRecord, CallerIds
from server.memory.domain import event_refs, trust
from server.memory.domain.decision_people import People
from server.memory.domain.lineage import CheckFlag, LineageEdge
from server.memory.domain.review_copy import CHANGED, ERROR_COPY, REFUSAL_COPY
from server.memory.domain.review_state import upgrade_review_id
from server.memory.store import MemoryRow, history, pg_memory
from server.memory.store.rows import identity_key
from server.observability import degradations
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from server.transport.arg_check import ignored_block
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH
from tests.unit.test_decision_review import (
    HEAD_ENTRY,
    HELD_ENTRY,
    HIDDEN,
    MID,
    SHA,
    T0,
    _decision,
    _hidden_world,
    _record_on,
    _World,
    past_the_limit,
    shadow_decision,
    stored_records,
)
from tests.unit.test_memory_verify import _sha, _token

ANA = "human:ana@acme.com"
BEN = "human:ben@acme.com"
CARL = "human:carl@acme.com"
BOT = "process:ci-bot"
OTHER = _sha("Decided Keep the Redis session cache.")


def _edge(origin: str = "meeting", flags: int = 0, uri: str = "zoom://m") -> LineageEdge:
    flag = CheckFlag(
        category="number",
        text="12",
        field="outcome",
        quote_index=0,
        char_start=1,
        char_end=3,
        offset_ms=None,
        said_at=None,
        suggestion="",
    )
    row = _decision()
    return LineageEdge(
        org="o",
        key=(row.namespace, row.agent, row.user_id, row.session_id, row.memory_key),
        doc_namespace="ns",
        source_uri=uri,
        memory_id=MID,
        section="Weekly",
        doc_revision=2,
        origin=origin,
        item_type="meeting_transcript" if origin == "meeting" else "slack_thread",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(flag,) * flags,
        state="live",
        cause="",
        kept_by="",
        pass_id="p",
    )


def _facts(*emails: str, uri: str = "zoom://m") -> ItemFacts:
    return ItemFacts(
        source_uri=uri,
        revision=2,
        title="Weekly planning",
        topic="Weekly",
        item_time=None,
        source_name="zoom",
        source_link="",
        recording_link="",
        participant_emails=frozenset(emails),
        recording_files=1,
    )


class _Op:
    """decision.review's reads beyond the records and the lease (`_World`): the namespace
    holding the id, the decision's edge, its meeting's facts, the callers' spellings and
    person keys and who writes the namespace; the attestation writes land on the head."""

    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        self.world = world
        self.held: dict[str, str] = {MID: "ns"}
        self.edge: LineageEdge | None = _edge()
        self.restating: list[LineageEdge] = []  # later sources of the decision, after `edge`
        self.facts: ItemFacts | None = _facts("ana@acme.com")
        self.later: ItemFacts | None = None  # a later document's, which the edge may quote
        self.facts_reads: list[list[str]] = []
        self.writers: set[str] = {BEN, CARL, BOT}
        self.person_keys: dict[str, tuple[str, ...]] = {}  # subject -> their person keys
        self.grant_unread = False  # the write grant read fails
        self.writes: list[dict[str, Any]] = []
        self.fail_writes: list[Exception] = []
        self.under_lease: list[MemoryRow] = []  # heads the reads under the lease answer first
        self.clock = T0 + timedelta(hours=1)
        world.heads[MID] = _decision()
        op = self

        async def namespace_for_id(org: str, mid: str, role: Any, **kw: Any) -> str | None:
            assert kw.get("strong")
            return op.held.get(mid)

        async def edges(org: str, keys: Any) -> dict[Any, list[LineageEdge]]:
            # Stored under the namespace's key, whichever name holds the decision's row.
            assert not any(naming.is_shadow(k[0]) for k in keys), keys
            return {keys[0]: [op.edge, *op.restating]} if op.edge is not None else {}

        async def item_facts(org: str, ns: str, uris: Any) -> dict[str, ItemFacts]:
            op.facts_reads.append(sorted(uris))
            if op.later is not None and op.later.source_uri in uris:
                return {op.later.source_uri: op.later}
            return {op.facts.source_uri: op.facts} if op.facts is not None else {}

        async def caller_ids(org: str, actor: str) -> CallerIds:
            subject = trust.subject_of(actor) if actor.startswith(HUMAN_PREFIX) else ""
            spellings = (subject, subject.split("@")[0]) if subject else ()
            return CallerIds(spellings, frozenset(op.person_keys.get(subject, ())))

        async def row_reach(org: str, ns: str, role: Any) -> bool | None:
            assert not naming.is_shadow(ns), ns  # a grant names no derived shadow
            if op.grant_unread:
                return None
            return trust.fold_principal(dr.deciding_actor()) in op.writers

        async def fallback_origins(org: str, cites: Any) -> dict[str, str]:
            return dict.fromkeys(cites, "document")

        async def write(row: MemoryRow, *, actor: str, verified_at: Any, sha: str, via: str) -> int:
            assert via == ""  # no sign-in in a unit test: every mark is a person's
            op.writes.append({"actor": actor, "verified_at": verified_at, "sha": sha})
            if op.fail_writes:
                raise op.fail_writes.pop(0)
            version = int(row.version) + 1
            world.heads[MID] = row.model_copy(
                update={
                    "version": version,
                    "verified_by": actor,
                    "verified_sha256": sha if actor else "",
                    "verified_at": verified_at,
                }
            )
            return version

        async def live_head(org: str, ns: str, mid: str, **_: Any) -> MemoryRow | None:
            if op.under_lease and world.leases and world.leases[-1].startswith("take"):
                return op.under_lease.pop(0)
            return world.heads.get(mid)

        def now() -> datetime:
            op.clock += timedelta(seconds=10)
            return op.clock

        async def no_item_reads(ctx: Any) -> None:
            return None

        async def no_per_item(org: str, memory_id: str) -> None:
            return None  # no collection reads this id through a mirror

        # The reviewer read no per-item document; `test_per_item_write` holds the refusal.
        monkeypatch.setattr(dr.labels, "refuse_drawn_from_items", no_item_reads)
        monkeypatch.setattr(dr, "namespace_for_id", namespace_for_id)
        monkeypatch.setattr(dr.decision_mirror, "collection_of_id", no_per_item)
        monkeypatch.setattr(dr.decision_sources, "edges_of_decisions", edges)
        monkeypatch.setattr(dr.discussion_reads, "item_facts", item_facts)
        monkeypatch.setattr(dr, "caller_ids", caller_ids)
        monkeypatch.setattr(dr, "row_reach", row_reach)
        monkeypatch.setattr(dr, "fallback_origins", fallback_origins)
        monkeypatch.setattr(mv, "write_attestation", write)
        monkeypatch.setattr(dr, "live_head_by_id", live_head)
        monkeypatch.setattr(dr, "_now", now)

    @property
    def head(self) -> MemoryRow:
        return self.world.heads[MID]


@pytest.fixture
def op(monkeypatch: pytest.MonkeyPatch) -> Any:
    set_current_auth(None)
    yield _Op(_World(monkeypatch), monkeypatch)
    set_current_auth(None)


def _as(actor: str) -> None:
    kind, subject = actor.split(":", 1)
    set_current_auth(_token(subject, sa=kind == "process"))


async def _review(
    actor: str, action: str = "confirm", *, sha: str = SHA, **kw: Any
) -> DecisionReviewOutput:
    _as(actor)
    hashed = {"if_match_sha256": sha} if action == "confirm" else {}
    return await dr.handle_decision_review(
        DecisionReviewInput(org="o", namespace="ns", memory_id=MID, action=action, **hashed, **kw)  # type: ignore[arg-type]
    )


def _verified(op: _Op) -> tuple[str, Any]:
    return op.head.verified_by, op.head.verified_at


def _second(at: datetime) -> datetime:
    return at.replace(microsecond=0, tzinfo=None)


# The gate, the declaration and the request


async def test_a_fleet_behind_answers_overloaded_before_any_read(op: _Op) -> None:
    op.world.fleet = False
    op.held.clear()  # no read reaches the store
    with pytest.raises(OverloadedError) as e:
        await _review(ANA)
    assert e.value.to_detail()["retry_after_s"] == 30
    assert op.world.records == [] and op.world.leases == []


def test_the_op_authorizes_on_the_row_and_is_hidden_from_agents() -> None:
    from server.operations.toolsets import _MCP_HIDDEN_OPS
    from server.transport.mcp_op import _INSTEAD

    decl = OPERATIONS_BY_NAME["decision.review"]
    assert decl.skip_namespace_authz and decl.row_scoped and decl.audit and decl.idempotent
    assert decl.required_role is Role.VIEWER
    assert "decision.review" in _MCP_HIDDEN_OPS and "decision.review" in _INSTEAD


async def test_an_audience_is_echoed_when_it_does_not_narrow_and_refused_when_it_does(
    op: _Op,
) -> None:
    """decision.review answers the decision's stored people, so it takes an audience as
    every content read does: the caller's own person is served and echoed, and an audience
    that narrows the read is refused 403 `audience_unsupported` before the handler runs, as
    for the other decision writes."""
    decl = OPERATIONS_BY_NAME["decision.review"]
    self_audience = reach.Audience("user", name="ben@acme.com", sent="user:ben@acme.com")
    with reach.bound(reach.Reach(org="o", person="ben@acme.com", audience=self_audience)):
        out = gates.echoed(decl, await _review(BEN))
    assert out.audience == "user:ben@acme.com" and out.changed
    body = DecisionReviewInput(
        org="o", namespace="ns", memory_id=MID, action="confirm", audience="group:g"
    )
    group = reach.Audience("group", name="g", sent="group:g")
    with (
        reach.bound(reach.Reach(org="o", audience=group)),
        pytest.raises(AuthInsufficientError) as refused,
    ):
        gates.read_scope(decl, _token("ben@acme.com"), body)
    assert refused.value.status_code == 403
    assert refused.value.to_detail()["reason"] == "audience_unsupported"


async def test_a_per_item_decision_reviewed_with_no_per_item_content_answers_as_missing(
    op: _Op, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision mined from a mirrored document is held in its namespace's derived shadow
    under a label set that carries the document (a per-item row). decision.review reads it
    by `live_head_by_id`, through the heads read by id, which no read scope of user and
    session narrows: the store keeps the row through the request's label scope, which reads
    a set that carries items only when the item check admits them. Under `include_per_item: false`
    the request reads no per-item set (`Rows.NONE`) and its answer has no `applied` to
    count what it leaves out, so no item is checked though the document's list admits the
    caller: the review answers 404 as for an id no namespace holds and writes nothing.
    With the field unset the same review checks the item to serve it and finds the row."""
    from server.auth import namespace_labels
    from server.auth.context import current_auth
    from server.auth.namespace_labels import ShadowSet, ShadowSets
    from server.core import label_scope, naming, per_item_scope
    from server.core.label_scope import ItemRef, ItemsChecked, LabelScope
    from server.memory.app import id_namespace
    from server.memory.store import reads

    mirror = "acl-" + "a" * 24
    doc = ItemRef(mirror, "https://docs.example.com/plan")
    shadow = naming.shadow_of("ns")
    mined = _decision(namespace=shadow, label_set_id=21)
    op.world.heads[MID] = mined

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        # A set of the document alone, which names no namespace a gate decides.
        return {s: ShadowSets((ShadowSet(21, (), 101, 1),) if s == shadow else ()) for s in shadows}

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        return [(101, doc.mirror, doc.source_uri)] if 101 in ids else []

    async def by_ids(org: str, ids: Any, names: str, params: Any, **_: Any) -> list[MemoryRow]:
        # Every head of the ids under the names read; the read judges each by the scope.
        return [mined] if MID in ids and shadow in params["lk_n"] else []

    async def loader(org: str, targets: Any) -> LabelScope:
        return await namespace_labels._with_shadows(org, LabelScope(targets=targets))

    counted: list[bool] = []

    async def admitting(org: str, items: Any) -> ItemsChecked:
        # The document's list admits the caller; each call says whether it ran for a count.
        counted.append(label_scope.counts_items())
        return ItemsChecked(frozenset(items))

    monkeypatch.setattr(dr, "live_head_by_id", id_namespace.live_head_by_id)
    monkeypatch.setattr(reads, "_clickhouse_rows_by_ids", by_ids)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(label_scope, "_item_check", admitting)
    label_scope.install(loader)
    decl = OPERATIONS_BY_NAME["decision.review"]

    def body(**sent: Any) -> DecisionReviewInput:
        return DecisionReviewInput(
            org="o", namespace="ns", memory_id=MID, action="confirm", if_match_sha256=SHA, **sent
        )

    _as(BEN)
    try:
        refused = body(include_per_item=False)
        gates.per_item(decl, current_auth(), refused, transport="http")
        assert per_item_scope.current().items is per_item_scope.Items.NONE
        with pytest.raises(NotFoundError) as hidden:
            await dr.handle_decision_review(refused)
        op.held.clear()
        with pytest.raises(NotFoundError) as missing:
            await dr.handle_decision_review(refused)
        assert counted == []
        assert hidden.value.status_code == 404
        assert hidden.value.to_detail() == missing.value.to_detail()
        assert (op.world.records, op.world.leases, op.writes) == ([], [], [])

        op.held[MID] = "ns"
        counted.clear()
        found = body()
        gates.per_item(decl, current_auth(), found, transport="http")
        assert per_item_scope.current().items is per_item_scope.Items.ADMITTED
        out = await dr.handle_decision_review(found)
        assert counted and not any(counted)
    finally:
        per_item_scope.clear()
    # The handler names the row's own namespace; the transport presents a shadow the
    # request's label scope let in as its target (`label_scope.present_answer`).
    assert out.changed and out.namespace == shadow and [w["actor"] for w in op.writes] == [BEN]


async def test_the_answer_notes_its_row_with_the_label_columns_the_fetch_selected(
    op: _Op,
) -> None:
    """The answer serves the decision's row read again, so the run's record takes that
    row's label set in its shadow and its removals, not every set the request may read
    there (`request_work.note_served_row`). Fails when the answer notes the namespace
    alone, which records the shadow's or the target's fallback."""
    from server.core import label_scope, naming

    shadow = naming.shadow_of("ns")
    mined = _decision(namespace=shadow, label_set_id=21, reach_removed=[])
    op.world.heads[MID] = mined
    _as(BEN)
    with request_work.collect_served() as served:
        out = await dr._answer(
            mined, [], None, changed=False, sha=SHA, action="reject", reopening=False
        )
    assert out.namespace == shadow
    assert served.namespaces == {"ns"} and served.label_sets == {(shadow, 21)}
    assert served.fallback_shadows == set() and served.fallback_targets == set()

    # A target row carrying a removal records the removal, not its target's fallback.
    entry = "finance#0:default_label"
    removed = _decision(reach_removed=[entry])
    op.world.heads[MID] = removed
    with request_work.collect_served() as served:
        await dr._answer(
            removed, [], None, changed=False, sha=SHA, action="reject", reopening=False
        )
    assert served.namespaces == {"ns"} and served.removals == {label_scope.removal_holder(entry)}
    assert served.fallback_targets == set()


def test_the_four_review_actions_are_taken_and_other_fields_are_named_ignored() -> None:
    for action in ("confirm", "correct", "reject", "withdraw"):
        DecisionReviewInput(org="o", namespace="ns", memory_id=MID, action=action)  # type: ignore[arg-type]
    with pytest.raises(pydantic.ValidationError):
        DecisionReviewInput(org="o", namespace="ns", memory_id=MID, action="verify")  # type: ignore[arg-type]
    for long in ({"note": "x" * 501}, {"reason": "x" * 501}):
        with pytest.raises(pydantic.ValidationError):
            DecisionReviewInput(org="o", namespace="ns", memory_id=MID, action="reject", **long)
    args = {"memory_id": MID, "action": "correct", "fields": {"outcome": "x"}, "stage": "final"}
    block = ignored_block(OPERATIONS_BY_NAME["decision.review"], args)
    assert block["ignored_args"] == ["stage"]


async def test_an_id_the_caller_cannot_read_answers_as_a_missing_one(op: _Op) -> None:
    op.held.clear()
    with pytest.raises(NotFoundError) as foreign:
        await _review(BEN)
    with pytest.raises(NotFoundError) as missing:
        await _review(BEN)
    assert foreign.value.to_detail() == missing.value.to_detail()
    assert "ns" not in str(foreign.value) and op.world.records == []


async def test_a_memory_that_is_no_decision_is_refused(op: _Op) -> None:
    op.world.heads[MID] = _decision(memory_type="fact")
    with pytest.raises(ValidationError) as e:
        await _review(BEN)
    assert e.value.to_detail()["reason"] == "not_a_decision"
    assert str(e.value) == ERROR_COPY["not_a_decision"].format(memory_type="fact")


async def test_a_malformed_hash_and_another_contents_hash_are_refused(op: _Op) -> None:
    with pytest.raises(ValidationError) as bad:
        await _review(BEN, sha="abc")
    assert bad.value.to_detail()["reason"] == "hash"
    with pytest.raises(PreconditionFailedError) as stale:
        await _review(BEN, sha=OTHER)
    assert str(stale.value) == CHANGED and stale.value.to_detail()["current_sha256"] == SHA
    op.world.heads[MID] = _decision(sensitivity="high")
    with pytest.raises(PreconditionFailedError) as high:
        await _review(BEN, sha=OTHER)
    assert high.value.to_detail()["current_sha256"] == ""
    assert op.world.records == [] and op.writes == []


async def test_a_call_with_no_person_behind_it_is_refused(
    op: _Op, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dr, "deciding_actor", lambda: "")
    with pytest.raises(AuthInsufficientError) as e:
        await dr.handle_decision_review(
            DecisionReviewInput(org="o", namespace="ns", memory_id=MID, action="withdraw")
        )
    assert e.value.to_detail()["reason"] == "person_required"
    assert op.world.records == []


# Who confirms


async def test_a_writer_confirms_and_the_confirmation_is_projected(op: _Op) -> None:
    out = await _review(BEN, note="checked against the runbook")
    (record,) = op.world.records
    assert (record.action, record.actor, record.via, record.participant) == (
        "confirm",
        BEN,
        "decision.review",
        False,
    )
    assert record.note == "checked against the runbook" and record.sha256_before == SHA
    assert _verified(op) == (BEN, _second(record.at))
    assert (out.changed, out.review_id, out.participant, out.sha256_before) == (
        True,
        record.review_id,
        False,
        SHA,
    )
    assert out.confirmation.state == "confirmed" and out.version == op.head.version
    assert out.actor == BEN
    ((name, kw),) = op.world.audits
    assert name == "decision.review.projection" and kw["actor"] == BEN


async def test_a_meetings_participant_confirms_with_read_access(op: _Op) -> None:
    op.writers.clear()
    op.edge = _edge(flags=2)
    out = await _review(ANA)
    (record,) = op.world.records
    assert record.participant and out.participant
    assert out.check_flags_reviewed == 2
    # A repeat checks no flag again.
    assert (await _review(ANA)).check_flags_reviewed == 0


@pytest.mark.parametrize("by", ["participant", "speaker"])
async def test_a_participant_known_by_a_person_key_alone_confirms(op: _Op, by: str) -> None:
    """Fails when a reader whose email the chat recorded nowhere is refused while a person
    key of theirs is one of its participants' or its outcome quote's speaker's, or when a
    reader with no such key is not refused as one who took no part."""
    op.writers.clear()
    op.person_keys["ana@acme.com"] = ("k-ana",)
    keys = frozenset({"k-ana"} if by == "participant" else ())
    op.facts = replace(_facts(), participant_keys=keys)
    op.edge = replace(_edge("chat"), speaker_keys=("k-ana",) if by == "speaker" else ())
    out = await _review(ANA)
    (record,) = op.world.records
    assert record.participant and out.participant
    with pytest.raises(AuthInsufficientError) as e:
        await _review(CARL)
    assert e.value.to_detail()["reason"] == "not_participant"


async def test_a_confirm_checks_the_flags_of_the_meeting_that_stated_the_text(op: _Op) -> None:
    """A chat restated a meeting decision and speaks for it: the flags the meeting set on
    the text are served, so a confirm checks them."""
    op.edge = replace(_edge(flags=2), stance="states", said_at=T0)
    op.restating = [
        replace(_edge("chat", uri="slack://c"), stance="restates", said_at=T0 + timedelta(hours=1))
    ]
    assert (await _review(BEN)).check_flags_reviewed == 2


@pytest.mark.parametrize(
    ("origin", "emails", "reason"),
    [
        ("meeting", ("dan@acme.com",), "not_participant"),
        ("chat", ("dan@acme.com",), "not_participant"),
        ("meeting", (), "no_participant_emails"),
        ("email", ("dan@acme.com",), "not_participant"),
        ("document", (), "no_participant_emails"),
    ],
)
async def test_a_reader_who_took_no_part_is_refused_without_naming_an_email(
    op: _Op, origin: str, emails: tuple[str, ...], reason: str
) -> None:
    op.writers.clear()
    op.edge = _edge(origin)
    op.facts = _facts(*emails)
    with pytest.raises(AuthInsufficientError) as e:
        await _review(ANA)
    assert e.value.to_detail()["reason"] == reason
    assert "@" not in str(e.value)
    assert op.world.records == [] and op.writes == []


@pytest.mark.parametrize(
    ("cited", "later", "attended", "reason"),
    [
        ("document", "meeting", "ana@acme.com", ""),
        ("meeting", "meeting", "dan@acme.com", "not_participant"),
        ("meeting", "document", "ana@acme.com", ""),
        ("meeting", "document", "dan@acme.com", "not_participant"),
    ],
)
async def test_a_later_source_that_speaks_judges_the_review(
    op: _Op, cited: str, later: str, attended: str, reason: str
) -> None:
    """A later source restated the decision and its edge speaks: the review is judged on
    its origin and on its own people, read after the cited document's, as the review
    queue offers it, whatever the cited document's origin and people."""
    op.writers.clear()
    op.facts = _facts() if cited == "document" else _facts("ana@acme.com")
    op.later = _facts(attended, uri="zoom://later")
    op.edge = _edge(later, uri="zoom://later")
    if reason:
        with pytest.raises(AuthInsufficientError) as e:
            await _review(ANA)
        assert e.value.to_detail()["reason"] == reason
    else:
        assert (await _review(ANA)).participant
    assert op.facts_reads == [["zoom://m"], ["zoom://later"]], "the cited one, then the later"


async def test_a_confirm_checks_the_flags_where_no_confirmation_its_readers_fold_stood(
    op: _Op,
) -> None:
    """Carl confirmed a shadow-stored mined decision on a version of it the caller does
    not read, which no read folds: Ben's confirm is the first its readers fold, so it
    checks the flags its stating edge serves. Fails when the state before the confirm is
    folded from every record of the id, which finds Carl's and counts no flag checked."""
    op.held[MID] = shadow_of("ns")
    op.world.heads[MID] = _decision(namespace=shadow_of("ns"))
    op.edge = _edge(flags=2)
    carl = op.world.add("confirm", CARL, 1)
    op.world.hidden.add(carl.review_id)
    out = await _review(BEN)
    assert out.confirmation.state == "confirmed" and out.check_flags_reviewed == 2


async def test_a_recorded_decision_takes_a_writers_confirm_only(op: _Op) -> None:
    op.world.heads[MID] = _decision(agent="claude", source_resource_id="")
    op.writers.clear()
    with pytest.raises(AuthInsufficientError) as e:
        await _review(ANA)
    assert str(e.value) == REFUSAL_COPY[("confirm", "writer_required")]
    op.writers.add(ANA)
    assert (await _review(ANA)).confirmation.state == "confirmed"


@pytest.mark.parametrize(
    ("actor", "action", "refused", "marked"),
    [
        (BEN, "confirm", True, True),  # the unread grant decided the refusal
        (ANA, "confirm", False, False),  # her attendance admits her: the grant decided nothing
        (CARL, "withdraw", True, False),  # nothing to withdraw, whatever the grant
    ],
)
async def test_an_unread_write_grant_marks_only_the_confirm_it_refuses(
    op: _Op, actor: str, action: str, refused: bool, marked: bool
) -> None:
    """Fails when a confirm refused while the write grant could not be read counts as the
    caller's error, or when a review the grant did not decide counts as the server's."""
    op.grant_unread = True
    request_work.begin()
    if refused:
        with pytest.raises((AuthInsufficientError, ValidationError)):
            await _review(actor, action)
    else:
        await _review(actor, action)
    assert fail_closed.answered_unverified() is marked


async def test_a_service_account_checks_and_never_withdraws(op: _Op) -> None:
    out = await _review(BOT)
    assert op.world.actions() == [("process_checked", BOT, "decision.review")]
    assert out.changed and op.head.verified_by == BOT and out.actor == BOT
    again = await _review(BOT)
    assert not again.changed and len(op.world.records) == 1
    for status in ("active", "rejected"):
        op.world.heads[MID] = op.head.model_copy(update={"status": status})
        with pytest.raises(AuthInsufficientError) as e:
            await _review(BOT, "withdraw")
        assert e.value.to_detail()["reason"] == "person_required"
        assert "service account" in str(e.value)


async def test_a_repeat_confirm_writes_no_record_and_keeps_the_projection(op: _Op) -> None:
    first = await _review(BEN)
    head = op.head
    again = await _review(BEN)
    assert not again.changed and again.review_id == first.review_id
    assert len(op.world.records) == 1 and op.head == head


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("via", ["decision.review", "upgrade"])
@pytest.mark.parametrize("earlier", [0, 100], ids=["older_build", "unread_version"])
async def test_a_confirm_again_is_recorded_where_the_earlier_one_does_not_fold(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, via: str, earlier: int
) -> None:
    """Ben confirmed the content of a shadow-stored decision (`shadow_decision`) on a version
    the caller does not read, or through a build that stored no version, and the head's
    attestation columns still name him: the answer folds no record of his, only the
    columns, so his confirm again records a new one, made on the version he reviews, and
    the answer folds it. The earlier one is a confirm, or the upgrade record a review
    stored for those columns, whose id is the one the answer's adopted record takes. Fails
    when the repeat is decided on every record of the id, which finds the earlier one, or
    on the upgrade record the answer adopts for the columns, which no record the read
    holds is: either records nothing and answers unchanged."""
    head, kept = await shadow_decision(
        monkeypatch, tmp_path, (earlier, BEN, "confirm", T0, {"via": via}), attested_by=BEN
    )
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    out = await _review(BEN)
    assert out.changed and out.confirmation.state == "confirmed"
    assert [b.actor for b in out.confirmation.by] == [BEN]
    assert await stored_records(kept) == [("confirm", BEN, earlier), ("confirm", BEN, 200)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("earlier", [0, 100], ids=["older_build", "unread_version"])
async def test_a_withdraw_takes_back_the_confirm_only_the_columns_stand_for(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, earlier: int
) -> None:
    """As above, Ben's confirm is folded from the head's attestation columns alone, the
    record behind them on a version he does not read or with no version. His withdraw is
    offered, as the answer shows him confirming, and takes back that record. Fails when
    the withdraw is judged, like a confirm, without the confirmation the columns stand
    for, which leaves him nothing to withdraw."""
    head, kept = await shadow_decision(
        monkeypatch, tmp_path, (earlier, BEN, "confirm", T0), attested_by=BEN
    )
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    out = await _review(BEN, "withdraw")
    assert out.changed
    assert await stored_records(kept) == [("confirm", BEN, earlier), ("withdraw", BEN, 200)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_withdraw_after_a_withdraw_takes_back_an_older_build_s_later_confirm(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ben confirmed version 200 of a shadow-stored decision and withdrew that confirm, and
    then confirmed it again through an older build, which stored no version and wrote the
    head's attestation columns naming him later than his withdraw. The answer folds his
    confirmation from those columns and offers his withdraw, which takes back the older
    build's confirm. Fails when the withdraw's repeat is decided on other records than its
    offer, which finds his earlier withdraw and answers unchanged."""
    later, last = T0 + timedelta(hours=1), T0 + timedelta(hours=2)
    head, kept = await shadow_decision(
        monkeypatch,
        tmp_path,
        (200, BEN, "confirm", T0),
        (200, BEN, "withdraw", later, {"withdraws": "confirm-200"}),
        (0, BEN, "confirm", last),
        attested_by=BEN,
        attested_at=last,
    )
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    out = await _review(BEN, "withdraw")
    assert out.changed
    assert await _withdraw_records(kept) == [
        ("confirm", 200, ""),
        ("withdraw", 200, "confirm-200"),
        ("confirm", 0, ""),
        ("withdraw", 200, "confirm-0"),
    ]


async def _withdraw_records(kept: KeptCH) -> list[tuple[str, int, str]]:
    rows = await kept.query_all(
        "SELECT action, reviewed_version, withdraws FROM loom.decision_reviews ORDER BY at"
    )
    return [(r["action"], int(r["reviewed_version"]), r["withdraws"]) for r in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("earlier", [0, 100], ids=["older_build", "unread_version"])
async def test_a_withdraw_takes_back_the_confirm_a_hidden_withdraw_left_standing(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, earlier: int
) -> None:
    """Ben confirmed version 200 of a shadow-stored decision, and withdrew that confirm
    through an older build, which stored no version, or on a version he no longer reads.
    His confirm stands in every read of version 200, which offers his withdraw. Fails when
    the withdraw's target is taken from every record alone, where his earlier withdraw
    already took the confirm back: the new withdraw names nothing, and the answer still
    names him confirming, as every retry would."""
    later = T0 + timedelta(hours=1)
    head, kept = await shadow_decision(
        monkeypatch,
        tmp_path,
        (200, BEN, "confirm", T0),
        (earlier, BEN, "withdraw", later, {"withdraws": "confirm-200"}),
    )
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    out = await _review(BEN, "withdraw")
    assert out.changed and [c.actor for c in out.confirmation.by] == []
    assert (await _withdraw_records(kept))[-1] == ("withdraw", 200, "confirm-200")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("status", ["active", "rejected"])
@pytest.mark.parametrize("earlier", [0, 100], ids=["older_build", "unread_version"])
async def test_a_withdraw_takes_back_the_mark_a_hidden_withdraw_left_standing(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, earlier: int, status: str
) -> None:
    """Ben marked version 200 of a shadow-stored decision wrong, and withdrew that mark
    through an older build, which stored no version and reopened the decision, or on a
    version he no longer reads. His mark stands in every read of version 200. Fails when
    his withdraw is offered on a rejected decision alone, which leaves the mark on the
    reopened one standing with no way to take it back, or when its target is taken from
    every record alone, where the earlier withdraw already took the mark back."""
    later = T0 + timedelta(hours=1)
    head, kept = await shadow_decision(
        monkeypatch,
        tmp_path,
        (200, BEN, "reject", T0),
        (earlier, BEN, "withdraw", later, {"withdraws": "reject-200"}),
    )
    head = head.model_copy(update={"status": status})
    op.held[MID] = head.namespace
    op.world.heads[MID] = head

    async def reopen_by_id(org: str, ns: str, mid: str, **kw: Any) -> bool:
        op.world.heads[mid] = op.world.heads[mid].model_copy(update={"status": "active"})
        return True

    monkeypatch.setattr(dr, "reopen_by_id", reopen_by_id)
    out = await _review(BEN, "withdraw")
    assert out.changed and out.confirmation.marked_wrong is None
    assert (await _withdraw_records(kept))[-1] == ("withdraw", 200, "reject-200")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("earlier", [0, 100], ids=["older_build", "unread_version"])
async def test_a_withdraw_after_a_withdrawn_confirm_takes_back_the_mark_left_standing(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, earlier: int
) -> None:
    """Ben's mark of version 200 stands in every read of it after a withdraw no reader
    folds reopened the decision, and he has since confirmed it and withdrawn that confirm.
    His withdraw is offered for the mark. Fails when a withdraw finds nothing of his to
    undo but a standing confirmation: it answers as a repeat of his newest record, the
    withdraw of his confirm, stores nothing, and the mark stays on every retry."""
    t1, t2, t3 = (T0 + timedelta(hours=h) for h in (1, 2, 3))
    head, kept = await shadow_decision(
        monkeypatch,
        tmp_path,
        (200, BEN, "reject", T0),
        (earlier, BEN, "withdraw", t1, {"withdraws": "reject-200"}),
        (200, BEN, "confirm", t2),
        (200, BEN, "withdraw", t3, {"withdraws": "confirm-200"}),
    )
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    out = await _review(BEN, "withdraw")
    assert out.changed and out.confirmation.marked_wrong is None
    assert (await _withdraw_records(kept))[-1] == ("withdraw", 200, "reject-200")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_withdraw_by_a_marker_who_is_no_admin_takes_back_their_own_mark_alone(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ben marked version 200 of a shadow-stored decision wrong and took that mark back
    through an older build, which stored no version and reopened the decision, and Carl
    marked it wrong through that build again. Ben, who is no namespace admin, reads his
    own mark standing and is offered its withdraw, which takes back that mark alone.
    Fails when the withdraw takes the newest mark among every record of the id, Carl's,
    which Ben cannot read: his withdraw is stored as an admin's and reopens the decision
    over Carl's mark."""
    t1, t2 = T0 + timedelta(hours=1), T0 + timedelta(hours=2)
    head, kept = await shadow_decision(
        monkeypatch,
        tmp_path,
        (200, BEN, "reject", T0),
        (0, BEN, "withdraw", t1, {"withdraws": "reject-200"}),
        (0, CARL, "reject", t2),
    )
    head = head.model_copy(update={"status": "rejected"})
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    op.writers.discard(BEN)
    reopened: list[str] = []

    async def reopen_by_id(org: str, ns: str, mid: str, **kw: Any) -> bool:
        reopened.append(mid)
        op.world.heads[mid] = op.world.heads[mid].model_copy(update={"status": "active"})
        return True

    monkeypatch.setattr(dr, "reopen_by_id", reopen_by_id)
    out = await _review(BEN, "withdraw")
    assert out.changed and (out.as_admin, out.reopened) == (False, False)
    assert (await _withdraw_records(kept))[-1] == ("withdraw", 200, "reject-200")
    rows = await kept.query_all(
        "SELECT fields FROM loom.decision_reviews WHERE action = 'withdraw' ORDER BY at"
    )
    assert list(rows[-1]["fields"]) == []
    assert reopened == [] and op.head.status == "rejected"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_admin_s_withdraw_takes_back_the_mark_they_read_and_leaves_a_hidden_one(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ana, a namespace admin, marked version 200 of a shadow-stored decision wrong and took
    that mark back through an older build, which stored no version, and Carl marked it
    wrong through that build again. Ana reads her own mark standing, which her withdraw
    takes back as her own; Carl's, which she cannot read, stays and keeps the decision
    rejected. Fails when an admin's withdraw takes the standing mark among every record
    of the id, Carl's: it is stored as an admin's, reopens the decision over his mark and
    leaves hers standing in every read of version 200."""
    t1, t2 = T0 + timedelta(hours=1), T0 + timedelta(hours=2)
    head, kept = await shadow_decision(
        monkeypatch,
        tmp_path,
        (200, ANA, "reject", T0),
        (0, ANA, "withdraw", t1, {"withdraws": "reject-200"}),
        (0, CARL, "reject", t2),
    )
    head = head.model_copy(update={"status": "rejected"})
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    op.writers.add(ANA)
    reopened: list[str] = []

    async def reopen_by_id(org: str, ns: str, mid: str, **kw: Any) -> bool:
        reopened.append(mid)
        op.world.heads[mid] = op.world.heads[mid].model_copy(update={"status": "active"})
        return True

    monkeypatch.setattr(dr, "reopen_by_id", reopen_by_id)
    out = await _review(ANA, "withdraw")
    assert out.changed and (out.as_admin, out.reopened) == (False, False)
    assert out.confirmation.marked_wrong is None
    assert (await _withdraw_records(kept))[-1] == ("withdraw", 200, "reject-200")
    rows = await kept.query_all(
        "SELECT fields FROM loom.decision_reviews WHERE action = 'withdraw' ORDER BY at"
    )
    assert list(rows[-1]["fields"]) == []
    assert reopened == [] and op.head.status == "rejected"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("earlier", [0, 100], ids=["older_build", "unread_version"])
async def test_a_withdraw_by_a_marker_who_is_no_admin_reopens_where_no_mark_stands(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, earlier: int
) -> None:
    """Ben, who is no namespace admin, marked version 200 of a shadow-stored decision wrong
    and withdrew that mark through an older build, which stored no version, or on a
    version he no longer reads, and the decision is still rejected. His mark stands in
    every read of version 200, and no mark stands among every record of the id. His
    withdraw takes back his mark and reopens the decision. Fails when his withdraw's
    target is taken from every record alone, where the earlier withdraw already took the
    mark back, or when it reopens only over a mark standing among every record."""
    head, kept = await shadow_decision(
        monkeypatch,
        tmp_path,
        (200, BEN, "reject", T0),
        (earlier, BEN, "withdraw", T0 + timedelta(hours=1), {"withdraws": "reject-200"}),
    )
    head = head.model_copy(update={"status": "rejected"})
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    op.writers.discard(BEN)
    reopened: list[str] = []

    async def reopen_by_id(org: str, ns: str, mid: str, **kw: Any) -> bool:
        reopened.append(mid)
        op.world.heads[mid] = op.world.heads[mid].model_copy(update={"status": "active"})
        return True

    monkeypatch.setattr(dr, "reopen_by_id", reopen_by_id)
    out = await _review(BEN, "withdraw")
    assert out.changed and out.confirmation.marked_wrong is None
    assert (out.status, out.as_admin, out.reopened) == ("active", False, True)
    assert (await _withdraw_records(kept))[-1] == ("withdraw", 200, "reject-200")
    rows = await kept.query_all(
        "SELECT fields FROM loom.decision_reviews WHERE action = 'withdraw' ORDER BY at"
    )
    assert list(rows[-1]["fields"]) == [] and reopened == [MID]


async def test_a_withdraw_of_a_mark_on_an_active_decision_reopens_nothing(op: _Op) -> None:
    """Ben marked the decision wrong and a person's edit since set it active again, which
    leaves his mark standing. He is offered its withdraw, which takes the mark back and
    answers that it reopened nothing, as does the same withdraw sent again, in its answer
    and its audit row. Fails when a withdraw that undoes a mark answers `reopened`
    whatever the decision's status was, or when its repeat does, unchanged, for a
    withdraw made on an active decision."""
    mark = op.world.add("reject", BEN, 1)
    op.world.heads[MID] = op.head.model_copy(
        update={"actor": CARL, "version": 101, "updated_at": T0 + timedelta(minutes=5)}
    )
    out = await _review(BEN, "withdraw")
    assert out.changed and (out.status, out.reopened) == ("active", False)
    assert op.world.records[-1].withdraws == mark.review_id
    again = await _review(BEN, "withdraw")
    assert (again.changed, again.status, again.reopened) == (False, "active", False)
    assert again.review_id == out.review_id and len(op.world.records) == 2
    sent = DecisionReviewInput(org="o", namespace="ns", memory_id=MID, action="withdraw")
    assert "reopened" not in dr.review_audit_subject(sent, again.model_dump())


async def test_under_postgres_a_withdraw_sent_again_reads_its_unpublished_version_in_the_journal(
    op: _Op, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ben's mark holds the decision rejected at version 100, and his withdraw reopens it.
    Under the Postgres memory authority version 100 is committed but its publication to
    ClickHouse's history is still owed: the same withdraw sent again reads that version's
    status in the journal and answers that it reopened the decision, as the first did.
    Fails when the repeat reads ClickHouse's history alone, which does not hold the version
    yet and answers no reopen."""
    op.world.add("reject", BEN, 1)
    op.world.heads[MID] = op.head.model_copy(update={"status": "rejected"})

    async def reopen_by_id(org: str, ns: str, mid: str, **kw: Any) -> bool:
        op.world.heads[mid] = op.world.heads[mid].model_copy(
            update={"status": "active", "version": 101}
        )
        return True

    monkeypatch.setattr(dr, "reopen_by_id", reopen_by_id)
    first = await _review(BEN, "withdraw")
    assert (first.changed, first.status, first.reopened) == (True, "active", True)
    journal: list[tuple[Any, str, int]] = []
    unpublished: list[dict[str, Any]] = []

    async def status_at_version(key: Any, memory_id: str, version: int) -> str | None:
        journal.append((key, memory_id, version))
        return "rejected" if version == 100 else None

    class _History:
        async def query_one(self, sql: str, params: dict[str, Any]) -> None:
            unpublished.append(params)  # ClickHouse holds no version 100 yet

    async def read(row: MemoryRow, version: int) -> str:
        # The authority answers for this read alone: the op's other reads are faked.
        with monkeypatch.context() as authority:
            authority.setattr(pg, "enabled", lambda: True)
            return await history.status_at_version(row, version, ch=_History())

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets)

    monkeypatch.setattr(dr, "status_at_version", read)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg_memory, "status_at_version", status_at_version)
    again = await _review(BEN, "withdraw")
    assert (again.changed, again.status, again.reopened) == (False, "active", True)
    assert journal == [(identity_key(op.head), MID, 100)] and unpublished == []


async def test_a_repeat_of_a_withdraw_an_older_build_stored_answers_that_it_reopened(
    op: _Op,
) -> None:
    """Ben marked the decision wrong and withdrew that mark through an older build, which
    stored no version and reopened the decision. The same withdraw sent again answers as a
    repeat that reopened it, as that build answered: it offered the withdraw of a mark on a
    rejected decision alone. Fails when a repeat reads the reopen in the history alone,
    where version 0 names no version."""
    mark = op.world.add("reject", BEN, 1)
    op.world.add("withdraw", BEN, 2, withdraws=mark.review_id)
    out = await _review(BEN, "withdraw")
    assert (out.changed, out.status, out.reopened) == (False, "active", True)
    assert len(op.world.records) == 2


async def test_a_decision_marked_wrong_takes_no_review(op: _Op) -> None:
    await _review(ANA)
    op.world.heads[MID] = op.head.model_copy(update={"status": "rejected"})
    with pytest.raises(ValidationError) as e:
        await _review(BEN)
    assert e.value.to_detail()["reason"] == "marked_wrong"
    with pytest.raises(ValidationError) as w:
        await _review(ANA, "withdraw")
    assert str(w.value) == ERROR_COPY["marked_wrong"]
    assert len(op.world.records) == 1


@pytest.mark.parametrize("attested", [False, True])
async def test_a_decision_its_sources_are_stating_again_takes_no_review(
    op: _Op, attested: bool
) -> None:
    """Fails when a review of a decision whose remaining sources state a version again
    writes anything before its 409, the record of an attestation no record explains
    included."""
    if attested:
        op.world.heads[MID] = _attested_before_records()
    op.world.rederiving.add(("ns", op.head.agent, "-", "-", op.head.memory_key))
    with pytest.raises(PreconditionFailedError) as e:
        await _review(BEN)
    assert e.value.to_detail()["reason"] == "rederiving"
    assert str(e.value) == ERROR_COPY["rederiving"]
    assert op.world.records == [] and op.writes == []


@pytest.mark.parametrize("read", ["edges", "rederiving"])
async def test_a_mined_decision_stored_in_the_shadow_is_reviewed_by_its_namespace_s_key(
    op: _Op, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """A mined decision stored in its namespace's derived shadow: its edges and
    re-derivations are stored under the namespace's key, where the trust read reads them.
    A confirm checks the flags its stating edge serves, and while its sources state it
    again the review is refused 409 before anything is written. Fails when the review
    reads them under the shadow's key, which holds none."""
    shadow = shadow_of("ns")
    op.held[MID] = shadow
    op.world.heads[MID] = _decision(namespace=shadow)
    named = ("ns", op.head.agent, "-", "-", op.head.memory_key)
    op.edge = _edge(flags=2)

    async def edges(org: str, keys: Any) -> dict[Any, list[LineageEdge]]:
        return {k: [op.edge] for k in keys if k == named}

    monkeypatch.setattr(dr.decision_sources, "edges_of_decisions", edges)
    if read == "edges":
        assert (await _review(BEN)).check_flags_reviewed == 2
        return
    op.world.rederiving.add(named)
    with pytest.raises(PreconditionFailedError) as e:
        await _review(BEN)
    assert e.value.to_detail()["reason"] == "rederiving"
    assert op.world.records == [] and op.writes == []


async def test_nothing_to_withdraw_is_refused(op: _Op) -> None:
    with pytest.raises(ValidationError) as e:
        await _review(ANA, "withdraw")
    assert e.value.to_detail()["reason"] == "nothing_to_withdraw"
    assert op.world.records == []


# Two people's confirmations (AC-T9)


async def test_two_confirmations_project_the_first_and_the_newest_time(op: _Op) -> None:
    op.writers.add(ANA)
    a = await _review(ANA)
    a_at = op.world.records[-1].at
    assert op.head.verified_by == ANA
    await _review(BEN)
    b_at = op.world.records[-1].at
    assert _verified(op) == (ANA, _second(b_at))
    # B withdraws: A stands, at A's time again.
    out = await _review(BEN, "withdraw")
    assert op.world.records[-1].withdraws == op.world.records[1].review_id
    assert _verified(op) == (ANA, _second(a_at))
    assert out.confirmation.state == "confirmed" and a.changed
    # A withdraws: nothing stands.
    await _review(ANA, "withdraw")
    assert _verified(op) == ("", None)
    assert op.world.audits[-1][1]["actor"] == ANA


async def test_the_first_withdrawing_leaves_the_second_projected(op: _Op) -> None:
    op.writers.add(ANA)
    await _review(ANA)
    await _review(BEN)
    b_at = op.world.records[-1].at
    await _review(ANA, "withdraw")
    assert _verified(op) == (BEN, _second(b_at))
    name, kw = op.world.audits[-1]
    assert name == "decision.review.projection"
    assert (kw["actor"], kw["subject"]["projected_actor"]) == (ANA, BEN)


async def test_a_withdraw_after_a_newer_confirm_brings_back_an_out_of_date_mark(op: _Op) -> None:
    """A confirms at t1; the issue the decision names closes; B confirms at t2, which
    clears the mark; B withdraws, so A's t1 is written back and the mark shows again."""
    await _review(CARL)
    closed = op.clock + timedelta(seconds=5)
    op.clock = closed
    await _review(BEN)

    def attested() -> bool:
        head = op.head.model_dump()
        return event_refs._confirmed_since({**head, "content_sha256": SHA}, closed)

    assert attested()
    await _review(BEN, "withdraw")
    assert op.head.verified_by == CARL and not attested()


async def test_a_withdraw_repeated_writes_no_record(op: _Op) -> None:
    await _review(BEN)
    first = await _review(BEN, "withdraw")
    again = await _review(BEN, "withdraw")
    assert not again.changed and again.review_id == first.review_id
    assert [a for a, _actor, _via in op.world.actions()] == ["confirm", "withdraw"]


# What the records and the ledger allow


async def test_a_decision_past_the_record_limit_takes_no_review(op: _Op) -> None:
    op.world.over_cap.add(MID)
    with pytest.raises(ValidationError) as e:
        await _review(BEN)
    assert e.value.to_detail()["reason"] == "review_history_full"
    assert op.world.records == [] and op.writes == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("hidden", HIDDEN)
async def test_a_review_projects_no_confirm_the_head_s_readers_do_not_read(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hidden: str
) -> None:
    """Ben confirmed the content of a shadow-stored decision where no reader of its head
    reads that confirm (`_hidden_world`). Carl's confirm of version 200 projects Carl onto
    the head, and his withdraw then projects nobody, as with no record of Ben's. Fails
    when the projection folds every record of the id, which writes Ben, the earlier
    confirmer, into the `verified_by` every reader of the head is served, and keeps him
    there after Carl's withdraw."""
    head, _kept = await _hidden_world(monkeypatch, tmp_path, hidden)
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    out = await _review(CARL)
    assert out.changed and op.head.verified_by == CARL
    out = await _review(CARL, "withdraw")
    assert out.changed and op.head.verified_by == ""


class _Refused(Exception):
    """The protection check's refusal (423), as a fake raises it."""


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("hidden", HIDDEN)
async def test_a_withdraw_ending_the_verification_the_head_s_readers_read_is_refused(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hidden: str
) -> None:
    """Carl's confirm of version 200 is the person's own verification that the columns of a
    protected shadow-stored decision name, and Ben confirmed it where no reader of version
    200 reads that (`_hidden_world`). Carl's withdraw would leave no person's own
    verification among the records the head's readers read, so the protection check
    refuses it (423) before a record is stored, as with no record of Ben's. Fails when the
    check projects every record of the id, where Ben's confirm still stands: the withdraw
    is stored, and its projection writes Ben into the `verified_by` every reader of the
    head is served."""
    head, kept = await _hidden_world(monkeypatch, tmp_path, hidden, (200, CARL, "confirm", T0))
    attested = {"verified_by": CARL, "verified_sha256": SHA, "verified_at": T0}
    op.held[MID] = head.namespace
    op.world.heads[MID] = head.model_copy(update=attested)
    refused: list[str] = []

    async def refuse_early(heads: Any, action: str) -> None:
        refused.append(action)
        raise _Refused

    monkeypatch.setattr(dr.protection_gate, "refuse_early", refuse_early)
    before = await stored_records(kept)
    with pytest.raises(_Refused):
        await _review(CARL, "withdraw")
    assert (refused, await stored_records(kept)) == (["unverify"], before)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("head_removed", [(), (HEAD_ENTRY,)], ids=["no_entry", "entry"])
@pytest.mark.parametrize("hidden", HIDDEN)
async def test_a_later_confirm_keeps_the_confirm_of_a_version_the_head_s_readers_read(
    op: _Op,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    hidden: str,
    head_removed: tuple[str, ...],
) -> None:
    """Carl confirms version 200 of a shadow-stored decision, whose projection writes version
    201 under the same label set, and Ben then confirms version 201. Version 200 and the
    head carry no removal entry or the same one, which Carl and Ben hold. Carl, who
    confirmed first, on a version every reader of the head reads, stays the projected
    confirmer, whatever was confirmed where no reader of it reads (`_hidden_world`). Fails
    when the projection folds only the records made on the version served, or, with the
    entry, when it takes the head's removal entries for none, which leaves out every
    other version carrying one: either projects Ben."""
    head, _kept = await _hidden_world(monkeypatch, tmp_path, hidden, head_removed=head_removed)
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    assert (await _review(CARL)).changed
    assert (op.head.version, op.head.verified_by) == (201, CARL)
    assert (await _review(BEN)).changed
    assert op.head.verified_by == CARL


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("hidden", [False, True], ids=["none", "past_the_limit"])
async def test_records_the_caller_does_not_read_take_no_part_in_the_record_limit(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hidden: bool
) -> None:
    """A shadow-stored decision holds one record its caller reads, Ana's confirm of version
    200, and, past the record limit (2 here), records of version 100, under another label
    set than the head's. Carl's confirm is recorded and answered, with Ana still the
    projected confirmer, as with no record of version 100. Fails when the limit counts
    every record of the id, which refuses the review 422 `review_history_full`."""
    monkeypatch.setattr(dr.store, "MAX_RECORDS_PER_DECISION", 2)
    later = T0 + timedelta(minutes=30)
    unread = (
        [(100, BEN, "confirm", T0), (100, BEN, "withdraw", T0, {"withdraws": "confirm-100"})]
        if hidden
        else []
    )
    head, kept = await shadow_decision(monkeypatch, tmp_path, *unread, (200, ANA, "confirm", later))
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    out = await _review(CARL)
    assert out.changed and [b.actor for b in out.confirmation.by] == [CARL, ANA]
    assert (await stored_records(kept))[-1] == ("confirm", CARL, 200)
    assert op.head.verified_by == ANA


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("past", [False, True], ids=["within_the_limit", "past_the_limit"])
async def test_an_admin_s_withdraw_reopening_past_the_limit_over_a_hidden_mark_is_refused(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, past: bool
) -> None:
    """Ana marked version 200 of a shadow-stored decision wrong, and Ben then marked version
    100 wrong, under another label set than the head's, which Carl, a namespace admin,
    cannot read: the decision is rejected. Carl's withdraw takes back Ana's mark, the one
    he reads, and Ben's keeps the decision rejected. Past the record limit among every
    record of the id, more than 500 (`past_the_limit`), no read Carl's review sends
    shows Ben's mark: the withdraw, which would reopen the decision over the records
    every reader of the head reads, is refused 422 `review_history_full` before its
    record, and the decision stays rejected. Fails when past the limit it is stored and
    reopens the decision over Ben's mark."""
    head, kept = await shadow_decision(
        monkeypatch,
        tmp_path,
        (200, ANA, "reject", T0),
        (100, BEN, "reject", T0 + timedelta(minutes=10)),
    )
    if past:
        await past_the_limit(kept, head)
    head = head.model_copy(update={"status": "rejected"})
    op.held[MID] = head.namespace
    op.world.heads[MID] = head
    reopened: list[str] = []

    async def reopen_by_id(org: str, ns: str, mid: str, **kw: Any) -> bool:
        reopened.append(mid)
        op.world.heads[mid] = op.world.heads[mid].model_copy(update={"status": "active"})
        return True

    monkeypatch.setattr(dr, "reopen_by_id", reopen_by_id)
    before = sorted(await _withdraw_records(kept))  # the padding shares its time
    if past:
        with pytest.raises(ValidationError) as e:
            await _review(CARL, "withdraw")
        assert e.value.to_detail()["reason"] == "review_history_full"
        assert sorted(await _withdraw_records(kept)) == before
    else:
        out = await _review(CARL, "withdraw")
        assert out.changed and (out.as_admin, out.reopened) == (True, False)
        assert (await _withdraw_records(kept))[-1] == ("withdraw", 200, "reject-200")
    assert (reopened, op.head.status, op.writes) == ([], "rejected", [])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("past", [False, True], ids=["within_the_limit", "past_the_limit"])
async def test_a_withdraw_past_the_limit_moves_no_edge_back_to_live(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, past: bool
) -> None:
    """Ana marked version 200 of a shadow-stored decision wrong, and a person's edit since
    left it active with her mark standing and its edge refused. Her withdraw takes the mark
    back and reopens nothing. Within the record limit its convergence moves the edge back
    to live; past the limit among every record of the id (`past_the_limit`), where a mark
    no reader of the head reads may stand, the withdraw is still taken and the edge stays
    refused. Fails when a review's own convergence moves edges back to live past the
    limit, or when a withdraw that reopens nothing is refused there."""
    head, kept = await shadow_decision(monkeypatch, tmp_path, (200, ANA, "reject", T0))
    if past:
        await past_the_limit(kept, head)
    edited = {"status": "active", "actor": CARL, "updated_at": T0 + timedelta(minutes=5)}
    op.held[MID] = head.namespace
    op.world.heads[MID] = head.model_copy(update=edited)
    op.edge = replace(_edge(), state="refused")
    moved: list[tuple[str, list[str]]] = []

    async def set_edge_state(edges: Any, *, state: str, **kw: Any) -> int:
        moved.append((state, [e.source_uri for e in edges]))
        return len(edges)

    monkeypatch.setattr(dr.decision_sources, "set_edge_state", set_edge_state)
    out = await _review(ANA, "withdraw")
    assert out.changed and (out.status, out.reopened) == ("active", False)
    assert (await _withdraw_records(kept))[-1] == ("withdraw", 200, "reject-200")
    assert moved == ([] if past else [("live", ["zoom://m"])])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("past", [False, True], ids=["within_the_limit", "past_the_limit"])
async def test_a_withdraw_that_reopens_nothing_past_the_limit_is_taken(
    op: _Op, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, past: bool
) -> None:
    """Ben marked version 200 of a shadow-stored decision wrong, Ana marked version 150
    wrong after him, and she withdrew that mark on version 160, which carries a removal
    entry the head does not: Ben, who is no namespace admin, reads her withdraw, and not
    every reader of the head does. The decision is rejected, and Ben's withdraw takes back
    his own mark, the one standing in his reads. Within the record limit it reopens the
    decision, as every record shows no other mark standing. Past the limit among every
    record of the id (`past_the_limit`), Ana's mark stands in the records every reader of
    the head reads, so the withdraw reopens nothing and is taken, and the decision stays
    rejected. Fails when every withdraw on a rejected decision past the limit is refused,
    or when it reopens the decision over Ana's mark."""
    head, kept = await shadow_decision(monkeypatch, tmp_path, (200, BEN, "reject", T0))
    await _record_on(kept, head, 150, ANA, "reject", at=T0 + timedelta(minutes=10))
    later = T0 + timedelta(minutes=20)
    await _record_on(
        kept, head, 160, ANA, "withdraw", at=later, withdraws="reject-150", removed=(HELD_ENTRY,)
    )
    if past:
        await past_the_limit(kept, head)
    op.held[MID] = head.namespace
    op.world.heads[MID] = head.model_copy(update={"status": "rejected"})
    op.writers.discard(BEN)
    reopened: list[str] = []

    async def reopen_by_id(org: str, ns: str, mid: str, **kw: Any) -> bool:
        reopened.append(mid)
        op.world.heads[mid] = op.world.heads[mid].model_copy(update={"status": "active"})
        return True

    monkeypatch.setattr(dr, "reopen_by_id", reopen_by_id)
    out = await _review(BEN, "withdraw")
    assert out.changed and (out.as_admin, out.reopened) == (False, not past)
    assert (await _withdraw_records(kept))[-1] == ("withdraw", 200, "reject-200")
    assert (reopened, op.head.status) == (([], "rejected") if past else ([MID], "active"))


def _attested_before_records() -> MemoryRow:
    """A head a build without review records attested: no record explains it."""
    return _decision(verified_by="human:dan@acme.com", verified_sha256=SHA, verified_at=T0)


async def test_an_attestation_no_record_explains_is_stored_before_the_confirm(op: _Op) -> None:
    op.world.heads[MID] = _attested_before_records()
    await _review(BEN)
    upgrade, confirm = op.world.records
    assert upgrade.review_id == upgrade_review_id(MID, SHA, "human:dan@acme.com", T0)
    assert (upgrade.via, confirm.actor) == ("upgrade", BEN)
    assert op.head.verified_by == "human:dan@acme.com"


@pytest.mark.parametrize("erasure", ["namespace", "unreadable"])
async def test_a_running_namespace_erasure_or_an_unread_ledger_refuses(
    op: _Op, erasure: str
) -> None:
    op.world.heads[MID] = _attested_before_records()
    op.world.erasure = erasure
    with pytest.raises(OverloadedError) as e:
        await _review(BEN)
    assert e.value.to_detail()["retry_after_s"] == 2
    assert op.world.records == [] and op.writes == []


@pytest.mark.parametrize("stored", ["ns", naming.shadow_of("ns")], ids=["namespace", "shadow"])
@pytest.mark.parametrize("admin", [True, False])
async def test_a_confirmer_past_the_spellings_read_refuses_the_review_by_the_callers_role(
    op: _Op, monkeypatch: pytest.MonkeyPatch, admin: bool, stored: str
) -> None:
    """Fails when decision.review of a decision whose earlier confirmer is past the
    spellings read answers a caller with the admin role on its namespace anything but 409
    `too_many_spellings`, or a writer without it anything but the retryable 503, or
    stores a record or writes the attestation; or when the role is asked of the name a
    decision is stored under in the derived shadow, which no grant names."""

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        assert ns == "ns", ns
        return admin if role >= Role.ADMIN else True

    monkeypatch.setattr(dr, "row_reach", row_reach)
    op.held[MID] = stored
    op.world.heads[MID] = _attested_before_records().model_copy(update={"namespace": stored})
    op.world.erasure = "past_bound"
    with pytest.raises(PreconditionFailedError if admin else OverloadedError) as e:
        await _review(BEN)
    detail = e.value.to_detail()
    if admin:
        assert detail["reason"] == "too_many_spellings" and "retry_after_s" not in detail
    else:
        assert detail["retry_after_s"] == 2 and "reason" not in detail
    assert op.world.records == [] and op.writes == []


async def test_a_head_moved_under_the_lease_refuses_a_confirm_and_moves_a_withdraw(
    op: _Op,
) -> None:
    moved = _decision(version=101, value="Decided Keep the Redis session cache.")
    op.under_lease = [moved]
    with pytest.raises(PreconditionFailedError) as e:
        await _review(BEN)
    assert str(e.value) == CHANGED and e.value.to_detail()["current_sha256"] == OTHER
    assert op.world.records == [] and op.writes == []
    await _review(BEN)
    op.under_lease = [moved]
    out = await _review(BEN, "withdraw")
    assert out.sha256_before == OTHER and op.world.records[-1].sha256_before == OTHER


@pytest.mark.parametrize("stored", ["ns", naming.shadow_of("ns")], ids=["namespace", "shadow"])
async def test_a_review_lands_on_the_shared_version_never_the_callers_kept_one(
    op: _Op, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """A person's kept version of a decision keeps its id beside the shared version, in the
    derived shadow, and is newer. Fails when any read of the head decision.review takes
    (`live_head_by_id`, `_head`, a write's read) answers with it, so the person would
    review their own version, which no other reader is served and the review queue never
    lists, refused as changed since the hash the queue served; when a served read of the
    head names any namespace but the one the decision is stored for, whose label scope
    judges the shadow's rows; or when a write's read names any but the name the row is
    stored under. The review lands on the shared version, wherever it is stored."""
    from server.memory import store as memory_repo
    from server.memory.app import id_namespace

    op.world.heads[MID] = _decision(namespace=stored)
    op.held[MID] = stored
    kept = _decision(
        namespace=naming.shadow_of("ns"),
        user_id="ben@acme.com",
        version=op.head.version + 1,
        value="Decided Keep the Redis session cache.",
        input_namespaces=[label_scope.kept_entry("ben@acme.com")],
    )
    reads: list[tuple[str, str, bool]] = []

    def answering(kind: str) -> Any:
        async def read(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, MemoryRow]:
            assert kw.get("strong")
            reads.append((kind, ns, bool(kw.get("shared"))))
            return {MID: op.head if kw.get("shared") else kept}

        return read

    async def by_id(memory_id: str, **_: Any) -> MemoryRow | None:
        reads.append(("by_id", "", False))
        return kept if memory_id == MID else None

    monkeypatch.setattr(dr, "live_head_by_id", id_namespace.live_head_by_id)
    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    monkeypatch.setattr(memory_repo, "heads_by_ids", answering("served"))
    monkeypatch.setattr(dr, "heads_by_ids", answering("served"))
    monkeypatch.setattr(dr, "heads_by_ids_for_write", answering("write"))
    out = await _review(BEN)
    assert out.changed and "served" in {kind for kind, _, _ in reads}
    assert all(shared for _, _, shared in reads), reads
    assert {ns for kind, ns, _ in reads if kind == "served"} == {"ns"}
    assert {ns for kind, ns, _ in reads if kind == "write"} <= {stored}
    assert [w["sha"] for w in op.writes] == [SHA]
    assert (op.head.namespace, op.head.user_id, op.head.verified_by) == (stored, "-", BEN)


async def test_the_shared_head_a_review_reads_is_the_one_noted_for_its_audit_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader's kept version of a decision keeps its id beside the shared version in the
    derived shadow, newer, and the request's label scope reads both. Fails when the read
    of the head a review acts on (`live_head_by_id` with `shared`) notes the kept version,
    which the review never acts on or serves, for the request's audit rows that name the
    decision, beside or instead of the shared one."""
    from server.core.label_scope import LabelScope
    from server.memory.app import id_namespace
    from server.memory.store import reads

    shadow = naming.shadow_of("ns")
    shared = _decision(namespace=shadow, label_set_id=7)
    kept = _decision(
        namespace=shadow,
        user_id="ben@acme.com",
        version=shared.version + 1,
        label_set_id=9,
        input_namespaces=[label_scope.kept_entry("ben@acme.com")],
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(
            targets=targets, shadows={naming.shadow_of(t): (7, 9) for t in targets or ()}
        )

    async def by_id(memory_id: str, **_: Any) -> MemoryRow:
        return kept  # a read by id serves the reader the newer of the two

    async def by_ids(org: str, ids: Any, names: str, params: Any, **_: Any) -> list[MemoryRow]:
        return [shared, kept]

    monkeypatch.setattr("server.core.pg.enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(reads, "_row_by_id", by_id)
    monkeypatch.setattr(reads, "_clickhouse_rows_by_ids", by_ids)
    with request_work.bind(request_work.RequestWork()):
        row = await id_namespace.live_head_by_id("o", shadow, MID, shared=True)
        noted = request_work.row_labels() or {}
    assert row is not None and (row.user_id, row.version) == ("-", shared.version)
    assert noted and {label["label_set_id"] for held in noted.values() for label in held} == {7}


async def test_a_change_to_the_version_alone_under_the_lease_stops_a_review(op: _Op) -> None:
    version = 2**60 + 1
    op.world.heads[MID] = _decision(version=version)
    op.under_lease = [_decision(version=version + 1)]
    with pytest.raises(PreconditionFailedError) as e:
        await _review(BEN, if_version=str(version))
    assert e.value.to_detail()["current_sha256"] == SHA
    assert not op.world.records and not op.writes and not op.under_lease


@pytest.mark.parametrize("version", [False, 1.5, "", "2.3", "-1", 2**64])
def test_the_review_version_is_an_exact_unsigned_integer(version: Any) -> None:
    with pytest.raises(pydantic.ValidationError):
        DecisionReviewInput(
            org="o", namespace="ns", memory_id=MID, action="correct", if_version=version
        )


async def test_a_projection_behind_is_said_and_the_repeat_writes_it(op: _Op) -> None:
    await _review(BEN)
    op.fail_writes = [RuntimeError("store down")]
    with degradations.scoped():
        out = await _review(BEN, "withdraw")
        notes = degradations.current()
    assert out.changed and op.head.verified_by == BEN
    assert any("followup_behind" in n for n in notes)
    again = await _review(BEN, "withdraw")
    assert not again.changed and op.head.verified_by == ""


async def test_a_review_cannot_follow_a_restored_copy_under_the_lease(op: _Op) -> None:
    op.under_lease = [_decision(version=101, agent="another")]
    with pytest.raises(NotFoundError):
        await _review(BEN)
    assert op.world.records == [] and op.writes == []


@pytest.mark.parametrize("moved", ["into_shadow", "out_of_shadow"])
async def test_a_review_answers_as_missing_when_its_head_moved_to_the_other_name(
    op: _Op, moved: str
) -> None:
    """The decision's row read before the lease is stored under one name of its
    namespace's key, and the head read under the lease under the other: a labelled write
    moved it between the namespace and its derived shadow, and the review's records were
    read under the first name. Fails when the guard compares the namespace's key, which
    both names share: the review goes on, deciding on the records of a name that holds no
    row."""
    shadow = shadow_of("ns")
    if moved == "into_shadow":
        op.under_lease = [_decision(version=101, namespace=shadow, label_set_id=7)]
    else:
        op.held[MID] = shadow
        op.world.heads[MID] = _decision(namespace=shadow, label_set_id=7)
        op.under_lease = [_decision(version=101)]
    with pytest.raises(NotFoundError):
        await _review(BEN)
    assert op.world.records == [] and op.writes == []


async def test_a_busy_lease_answers_overloaded(op: _Op) -> None:
    op.world.busy = True
    with pytest.raises(OverloadedError) as e:
        await _review(BEN)
    assert e.value.to_detail()["retry_after_s"] == 1 and op.world.records == []


def test_the_audit_row_names_the_review_and_never_the_note() -> None:
    out = DecisionReviewOutput(
        changed=True,
        memory_id=MID,
        namespace="ns",
        version=101,
        content_sha256=SHA,
        status="active",
        confirmation={"state": "confirmed"},
        review_id="r1",
        sha256_before=SHA,
        participant=True,
    ).model_dump(mode="json")
    inp = DecisionReviewInput(
        org="o", namespace="ns", memory_id=MID, action="confirm", if_match_sha256=SHA, note="n"
    )
    assert dr.review_audit_subject(inp, out) == {
        "memory_id": MID,
        "action": "confirm",
        "via": "decision.review",
        "participant": True,
        "review_id": "r1",
        "changed": True,
    }


async def test_a_review_names_a_decision_carrying_a_removal_only_to_its_readers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store's read of the shared head notes the reviewed head: the review's audit row,
    which names the decision by id, carries its label when it carries a removal, and none
    when it is plain."""
    import json

    from server.memory.store import reads
    from server.observability.audit import audit_row

    removal = "finance#0:default_label"
    removed = [True]

    async def namespace_for_id(org: str, mid: str, role: Any, **kw: Any) -> str | None:
        return "ns"

    async def rows_by_ids(org: str, ids: Any, names: str, params: Any, **_: Any) -> list[MemoryRow]:
        reach = (removal,) if removed[0] else ()
        return [_decision().model_copy(update={"reach_removed": reach})]

    monkeypatch.setattr(dr, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(reads, "_clickhouse_rows_by_ids", rows_by_ids)
    label = {
        "namespace": "ns",
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [removal],
    }
    for labels in ([label], None):
        removed[0] = labels is not None
        with request_work.bind(request_work.RequestWork()):
            row, _ = await dr._reviewed_row("o", MID)
            subject = {"memory_id": str(row.memory_id), "action": "confirm"}
            stored = json.loads(audit_row("decision.review", "o", "ns", "x", subject)["subject"])
        assert stored.get("row_labels") == labels, stored


# Per-item decisions

PER_ITEM_MIRROR = "acl-" + "c" * 24
GOVERNING = "https://chat.example.com/plan"


class _PerItem:
    """MID as a per-item decision of the collection `ns`, read in its mirror and governing
    from `GOVERNING`: whether the caller's own list admits them, who took part in the
    governing item, and the roles the review asked of the collection."""

    def __init__(self, op: _Op, monkeypatch: pytest.MonkeyPatch) -> None:
        self.admitted = True
        self.participants: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        self.roles: list[Any] = []
        self.judged: list[Any] = []
        op.held.clear()
        op.world.heads[MID] = _decision(namespace=PER_ITEM_MIRROR)
        item = self
        reach = dr.row_reach

        async def collection_of_id(org: str, mid: str) -> tuple[str, str] | None:
            return ("ns", PER_ITEM_MIRROR) if mid == MID else None

        async def admitted_item(org: str, collection: str, mirror: str, key: str) -> str:
            assert (collection, mirror) == ("ns", PER_ITEM_MIRROR)
            return GOVERNING if item.admitted else ""

        async def row_reach(org: str, ns: str, role: Any) -> bool | None:
            item.roles.append((ns, role))
            return await reach(org, ns, role)

        async def active_record(head: MemoryRow) -> Any:
            record = {"scope": "item", "origin_item": GOVERNING}
            return ActiveRecord("r1", record, People(), head.agent, 1, "")

        async def participants_of(org: str, ns: str, uris: Any) -> dict[str, Any]:
            assert ns == PER_ITEM_MIRROR
            return {u: item.participants[u] for u in uris if u in item.participants}

        async def unreviewed(org: str, mirror: str, items: Any, **kw: Any) -> frozenset[str]:
            item.judged.append(dict(items))
            return frozenset()

        monkeypatch.setattr(dr.decision_mirror, "collection_of_id", collection_of_id)
        monkeypatch.setattr(dr.decision_mirror, "admitted_item", admitted_item)
        monkeypatch.setattr(dr, "row_reach", row_reach)
        monkeypatch.setattr(dr, "_active_record", active_record)
        monkeypatch.setattr(
            dr.decision_review_rights.discussion_reads, "participants_of", participants_of
        )
        monkeypatch.setattr(dr.decision_review_rights, "unreviewed", unreviewed)


@pytest.fixture
def per_item(op: _Op, monkeypatch: pytest.MonkeyPatch) -> _PerItem:
    return _PerItem(op, monkeypatch)


async def test_a_per_item_decision_the_list_refuses_answers_as_missing_before_any_role(
    op: _Op, per_item: _PerItem
) -> None:
    """Fails when a writer of the collection the decision's list refuses is told anything
    but that the id is missing, or when a role is asked of them first."""
    per_item.admitted = False
    with pytest.raises(NotFoundError) as refused:
        await _review(BEN)
    op.world.heads.pop(MID)
    with pytest.raises(NotFoundError) as missing:
        await _review(BEN)
    assert refused.value.to_detail() == missing.value.to_detail()
    assert per_item.roles == [] and op.world.records == [] and op.writes == []


async def test_a_label_condition_that_could_not_verify_marks_a_per_item_review(
    op: _Op, per_item: _PerItem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the review of a per-item decision, whose read of the row in the mirror
    runs as private work until the item's list admits the caller, drops the mark of the
    label condition that read builds when it rests on a gate read that could not verify
    (`live_head_by_id`, through the heads read by id): the request counted as answered."""
    from tests.unit._unverified_label import unverified_label_condition

    unverified, head = unverified_label_condition(monkeypatch), dr.live_head_by_id

    async def live_head(*args: Any, **kwargs: Any) -> MemoryRow | None:
        await unverified()
        return await head(*args, **kwargs)

    monkeypatch.setattr(dr, "live_head_by_id", live_head)
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        _row, collection = await dr._reviewed_row("o", MID)
    assert collection == "ns" and bag.answered_unverified


async def test_a_writer_reviews_a_per_item_decision_under_its_collection_and_says_why(
    op: _Op, per_item: _PerItem
) -> None:
    """Fails when an admitted writer's review of a per-item decision is not answered under
    the collection with `review_rule: writer`, when the roles are read on the mirror, or
    when the audit row does not record the rule."""
    out = await _review(BEN)
    assert (out.namespace, out.review_rule, out.changed) == ("ns", "writer", True)
    assert {ns for ns, _ in per_item.roles} == {"ns"}
    inp = DecisionReviewInput(
        org="o", namespace="ns", memory_id=MID, action="confirm", if_match_sha256=SHA
    )
    subject = dr.review_audit_subject(inp, out.model_dump(mode="json"))
    assert subject["review_rule"] == "writer"


async def test_a_per_item_review_s_audit_row_is_listed_only_to_a_reader_the_decision_admits(
    op: _Op, per_item: _PerItem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a viewer of the collection the item's list leaves out is served the
    audit row of a participant's review of a per-item decision, filed under the
    collection: it names the decision's id, its reviewer and when. The row carries the
    decision's key and the entry of the item it governs from, by a keyed hash of its
    address, so a reader the decision's own check admits through that item is served it,
    and nobody once the decision governs from another item."""
    import json

    from server.core import audit_label, per_item_scope
    from server.core.per_item_scope import RequestFacts
    from server.observability.audit import audit_row

    op.writers.clear()
    per_item.participants = {GOVERNING: (frozenset({"ana@acme.com"}), frozenset())}
    inp = DecisionReviewInput(
        org="o", namespace="ns", memory_id=MID, action="confirm", if_match_sha256=SHA
    )
    with request_work.bind(request_work.RequestWork()):
        out = await _review(ANA)
        subject = dr.review_audit_subject(inp, out.model_dump(mode="json"))
        stored = str(audit_row("decision.review", "o", out.namespace, ANA, subject)["subject"])
    assert (out.namespace, out.review_rule) == ("ns", "participant")
    governs = {"item": GOVERNING}

    async def decisions(org: str, collection: str, mirror: str, keys: Any) -> dict[str, str]:
        assert (collection, mirror) == ("ns", PER_ITEM_MIRROR)
        if not per_item.admitted:
            return {}
        return {k: dr.decision_mirror.item_hmac(mirror, governs["item"]) for k in keys}

    monkeypatch.setattr(audit_label, "_decision_items", decisions)
    monkeypatch.setattr(audit_label, "_copies_check", lambda names: list(names) == ["ns"])
    listing = per_item_scope.resolve(None, None, RequestFacts(op="audit.list", transport="http"))

    async def listed() -> bool:
        with request_work.bind(request_work.RequestWork()), per_item_scope.bound(listing):
            return (await audit_label.served("o", [stored]))[0]

    per_item.admitted = False  # a viewer of the collection the item's list leaves out
    assert not await listed()
    per_item.admitted = True  # the participant, whom the list admits
    assert await listed()
    governs["item"] = "https://chat.example.com/later"
    assert not await listed()
    digest = dr.decision_mirror.item_hmac(PER_ITEM_MIRROR, GOVERNING)
    assert json.loads(stored)["memory_key"] == op.head.memory_key
    assert json.loads(stored)[audit_label.FIELD] == [
        audit_label.item_entry("ns", PER_ITEM_MIRROR, digest)
    ]
    assert GOVERNING not in stored


async def test_a_participant_of_the_governing_item_reviews_as_a_writer_does(
    op: _Op, per_item: _PerItem
) -> None:
    """Fails when a reader who took part in the item a per-item decision governs from is
    not offered a writer's actions, or is offered them for a later item only."""
    op.writers.clear()
    op.facts = _facts()  # the quoted item records nobody: only the governing item counts
    per_item.participants = {GOVERNING: (frozenset({"ana@acme.com"}), frozenset())}
    out = await _review(ANA)
    assert (out.review_rule, out.namespace) == ("participant", "ns")
    assert per_item.judged == []  # a reviewer needs no no-reviewer check


async def test_a_participant_of_a_later_item_only_takes_no_writers_action(
    op: _Op, per_item: _PerItem
) -> None:
    """Fails when a person who took part only in the item a later version quotes reviews
    a per-item decision as a writer: they confirm as any participant of that item, and the
    decision's reviewers are judged on its governing item."""
    op.writers.clear()
    op.facts = _facts("ana@acme.com")
    per_item.participants = {GOVERNING: (frozenset({"dan@acme.com"}), frozenset())}
    out = await _review(ANA)
    assert (out.review_rule, out.participant) == ("", True)
    assert per_item.judged == [{"": GOVERNING}]
