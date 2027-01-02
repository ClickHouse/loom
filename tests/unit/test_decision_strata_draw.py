"""knowledge.suites.decision_sample without ClickHouse: the stated rule and its sentence,
the input bounds, the draw per origin in the seeded hash order with linked sets, the
fleet gate before any statement, one open task at a time, the reader's checks of the
items a reply names, and erasure's reach into loom.decision_strata."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as InputError

from server.auth import machines
from server.auth.context import set_current_auth
from server.core import label_scope, per_item_scope, request_work
from server.core.ch import sequential_reads_active
from server.core.diagnostics import codes_only
from server.core.errors import (
    BackendUnavailableError,
    CursorInvalidError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.paths import MIGRATIONS_DIR
from server.core.per_item_scope import Items, Rows
from server.erasure.store import census, mutations, predicates
from server.knowledge.api.models_decision_strata import (
    DecisionSampleInput,
    DecisionSampleOutput,
    SampleRuleIn,
)
from server.knowledge.app import decision_strata as app
from server.knowledge.app import document_reads
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain import decision_strata as ds
from server.knowledge.domain import rolling
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.documents import RevisionHead
from server.memory.api.models_decision import DecisionReviewInput
from server.memory.app import decision_mirror, decision_sample
from server.memory.app import decision_review as dr
from server.memory.app.decision_sample import Review
from server.memory.app.decision_trust import ActiveRecord
from server.memory.domain.decision_people import People
from server.memory.domain.decision_scope import decision_key, item_key
from server.memory.domain.lineage import EXTRACTOR_AGENT, EXTRACTOR_WRITER, ITEM_TYPES, origin_of
from server.memory.store import decision_sample as sample_store
from server.memory.store.records import DecisionRecord, JudgedRecord
from tests.unit.principals import acting_as, principal
from tests.unit.test_decision_review import MID, SHA, _World
from tests.unit.test_decision_review import _decision as review_decision
from tests.unit.test_decision_review_op import BEN, _Op
from tests.unit.test_decision_review_op import _as as review_as

TABLE = "loom.decision_strata"
# The namespace's live mirror: its per-item documents and the decisions mined from them.
MIRROR = "policies-mirror"
SINCE = datetime(2027, 1, 1, tzinfo=UTC)
UNTIL = datetime(2027, 3, 31, tzinfo=UTC)
# The answer a report gives, which the `drawn` fixture replaces for the draw's own answer.
STRATA_GET = app.get
# The real review read, which the `drawn` fixture replaces for the draw's own answer.
REVIEWS = decision_sample.reviews


def _rule(**changes: Any) -> ds.SampleRule:
    base: dict[str, Any] = {
        "origins": ("meeting", "chat", "email", "issue", "document"),
        "precision_per_origin": 100,
        "documents_per_origin": 30,
        "linked": True,
        "since": SINCE,
        "until": UNTIL,
        "sources": (),
        "seed": 4821,
    }
    return ds.SampleRule(**(base | changes))


def _input(action: str = "get", **fields: Any) -> DecisionSampleInput:
    return DecisionSampleInput(org="acme", namespace="policies", action=action, **fields)


# --- the rule -------------------------------------------------------------------------------


def test_the_rule_text_states_the_defaults() -> None:
    assert ds.rule_text(_rule()) == (
        "Per origin (meeting, chat, email, issue, document), the first 100 mined decisions"
        " and the first 30 documents of every source that is not rolling and either mines"
        " decisions or is mirrored, with item time from 2027-01-01 to 2027-03-31, in the"
        " order of a hash of seed 4821 and each decision's key or document's address; each"
        " sampled document's set adds up to 3 documents linked to it."
    )


def test_the_rule_text_states_a_narrowed_rule() -> None:
    rule = _rule(
        origins=("chat",),
        precision_per_origin=0,
        documents_per_origin=5,
        linked=False,
        since=datetime(2027, 2, 1, 9, 30, tzinfo=UTC),
        sources=("wiki", "tickets"),
        seed=7,
    )
    assert ds.rule_text(rule) == (
        "Per origin (chat), the first 0 mined decisions and the first 5 documents of the"
        " sources wiki, tickets that are not rolling and either mine decisions or are"
        " mirrored, with item time from 2027-02-01 09:30:00 UTC to 2027-03-31, in the order"
        " of a hash of seed 7 and each decision's key or document's address."
    )


def test_the_task_body_reads_back_as_the_rule_and_as_the_wire_rule() -> None:
    rule = _rule(origins=("meeting", "document"), sources=("wiki",))
    body = ds.rule_to_json(rule)
    assert ds.rule_from_json(body) == rule
    wire = app.wire_rule(ds.rule_from_json(body))
    assert (wire.origins, wire.sources, wire.seed) == (["meeting", "document"], ["wiki"], 4821)
    assert wire.since == SINCE and wire.until == UNTIL


def test_an_item_id_is_fixed_per_task_and_item() -> None:
    one = ds.sampled_id("t1", "labelling", "policies", "doc://a")
    assert one == ds.sampled_id("t1", "labelling", "policies", "doc://a")
    assert len(one) == 32
    assert (
        len(
            {
                one,
                ds.sampled_id("t2", "labelling", "policies", "doc://a"),
                ds.sampled_id("t1", "precision", "policies", "doc://a"),
                ds.sampled_id("t1", "labelling", "policies-mirror", "doc://a"),
                ds.sampled_id("t1", "labelling", "policies", "doc://b"),
            }
        )
        == 5
    )


@pytest.mark.parametrize(
    "rule",
    [
        {"origins": ["meeting", "chat", "email", "issue", "document", "meeting"]},
        {"origins": ["voice"]},
        {"precision_per_origin": 501},
        {"documents_per_origin": -1},
        {"documents_per_origin": 201},
        {"sources": [f"s{i}" for i in range(33)]},
        {"seed": ds.SEED_MAX + 1},
        {"since": "2027-01-01T00:00:00"},  # a time with no zone
    ],
)
def test_a_rule_out_of_bounds_is_refused(rule: dict[str, Any]) -> None:
    with pytest.raises(InputError):
        SampleRuleIn.model_validate(rule)


@pytest.mark.parametrize("action", ["get", "close"])
def test_a_rule_with_another_action_is_refused(action: str) -> None:
    with pytest.raises(InputError, match="draw"):
        _input(action, rule=SampleRuleIn())
    assert _input("draw", rule=SampleRuleIn()).rule == SampleRuleIn()


def test_a_task_id_with_a_draw_is_refused() -> None:
    with pytest.raises(InputError, match="task_id"):
        _input("draw", task_id="t1")
    assert _input("close", task_id="t1").task_id == "t1"


def test_the_rule_resolves_every_default() -> None:
    before = datetime.now(UTC)
    rule = app.resolve_rule(SampleRuleIn(), ["wiki"])
    assert rule.origins == ("meeting", "chat", "email", "issue", "document")
    assert (rule.precision_per_origin, rule.documents_per_origin, rule.linked) == (100, 30, True)
    assert before <= rule.until <= datetime.now(UTC)
    assert rule.until - rule.since == timedelta(days=ds.WINDOW_DAYS_DEFAULT)
    assert rule.sources == () and 0 <= rule.seed <= ds.SEED_MAX
    asked = SampleRuleIn(origins=["document", "meeting"], sources=["wiki", "wiki"], seed=3)
    narrowed = app.resolve_rule(asked, ["wiki"])
    assert (narrowed.origins, narrowed.sources, narrowed.seed) == (
        ("meeting", "document"),
        ("wiki",),
        3,
    )


@pytest.mark.parametrize(
    ("since", "until"),
    [
        (UNTIL, UNTIL),
        (UNTIL, SINCE),
        (SINCE, SINCE + timedelta(days=ds.WINDOW_DAYS_MAX, seconds=1)),
    ],
)
def test_an_empty_or_too_wide_window_is_refused(since: datetime, until: datetime) -> None:
    with pytest.raises(ValidationError) as e:
        app.resolve_rule(SampleRuleIn(since=since, until=until), [])
    assert e.value.extra["reason"] == "window"


def test_a_source_the_namespace_does_not_hold_is_refused() -> None:
    with pytest.raises(ValidationError) as e:
        app.resolve_rule(SampleRuleIn(sources=["wiki", "tickets"]), ["wiki"])
    assert e.value.extra == {"reason": "unknown_source", "source": "tickets"}


# --- the origin keys ------------------------------------------------------------------------

_METADATA = [
    {"ingested_format": "transcript", "source_kind": "recording", "title": "Weekly"},
    {"ingested_format": "transcript"},
    {"source_kind": "slack", "channel": "C1", "source_item_type": "slack_thread"},
    {"source_kind": "slack"},
    {"source_kind": "mail", "source_item_type": "email_thread"},
    {"source_kind": "issues", "source_item_type": "issue_thread", "number": 4},
    *({"source_item_type": t} for t in ITEM_TYPES),
    {"ingested_format": "pdf", "title": "Handbook", "source_modified_at": "2027-01-02"},
    {},
    {"source_kind": "notion", "page_id": "p1", "author_tags": ["a"], "extra": {"x": 1}},
]


@pytest.mark.parametrize("metadata", _METADATA)
def test_a_document_reads_the_same_origin_cut_to_its_origin_keys(
    metadata: dict[str, Any],
) -> None:
    cut = {k: metadata[k] for k in ds.ORIGIN_KEYS if k in metadata}
    assert origin_of(cut, widened=True) == origin_of(metadata, widened=True)
    row = {k: str(metadata.get(k, "")) for k in ds.ORIGIN_KEYS}
    assert app._origin(row) == origin_of(metadata, widened=True)


# --- the sources drawn ----------------------------------------------------------------------


def _source(name: str, kind: str = "notion", **fields: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme", namespace="policies", name=name, kind=kind, source_id=name, **fields
    )


def _drawn(src: KnowledgeSource, mining_json: str = "") -> bool:
    return app.drawn_from(src, rolling.rolling_of(src), mining_json)


def test_a_draw_takes_the_mined_and_the_mirrored_sources_that_are_not_rolling() -> None:
    """Fails when a draw takes a source the miner skips that is not mirrored, or a rolling
    one, or leaves out a mined or a mirrored source that keeps its copies, an assigned one
    whose controls turn mining on included."""
    mirrored = {"access": "mirrored"}
    assigned = {"credential_mode": "worker", "worker_subject": "sa:scout"}
    on = '{"mine_decisions": true}'
    assert _drawn(_source("wiki"))
    assert _drawn(_source("pages", credential_mode="connected", **mirrored))
    assert _drawn(_source("notes", "mcp", **assigned, **mirrored))
    assert not _drawn(_source("wiki", mine_decisions=False), on)
    # An assigned source's switch is its controls', never its row's.
    assert not _drawn(_source("notes", "mcp", **assigned))
    assert _drawn(_source("notes", "mcp", **assigned), on)
    # Its kind's terms keep a copy for a window, the mirrored one's too.
    assert not _drawn(_source("drive", "gdrive"))
    assert not _drawn(_source("drive", "gdrive", **mirrored))
    # A worker-fed source whose terms in force bound its copies.
    fed = _source("notes", "mcp", **assigned, **mirrored)
    assert not app.drawn_from(fed, rolling.Rolling(7, True), "")
    # Attested and setting no window, it keeps its copies as any source, and is mined.
    attested = {"terms_attestation": {"at": "2027-01-01T00:00:00+00:00", "sha256": "0" * 64}}
    assert _drawn(_source("drive", "gdrive", kind_options=attested))
    assert not _drawn(_source("drive", "gdrive", kind_options={**attested, "rolling_days": 30}))


async def test_a_draw_reads_the_switch_of_an_assigned_source_from_its_controls(
    held: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a draw leaves out an assigned source whose controls turn mining on, or
    reads controls for a source whose switch is its row's."""
    from server.knowledge.domain import source_controls as controls_domain
    from server.knowledge.store import source_controls as controls_store

    worker = {"credential_mode": "worker", "worker_subject": "sa:scout"}
    on, off = _source("notes", "mcp", **worker), _source("tickets", "mcp", **worker)
    asked: list[list[str]] = []
    drawn: list[list[str]] = []

    def row(src: KnowledgeSource, mining_json: str) -> dict[str, Any]:
        controls = controls_domain.defaults(src.kind, src.source_id)
        controls = dataclasses.replace(controls, mining_json=mining_json)
        return controls_store.controls_row(src, controls, "", actor="human:ana@acme.com", version=1)

    async def latest_task(org: str, namespace: str) -> None:
        return None

    async def list_sources(org: str, namespace: str) -> list[KnowledgeSource]:
        return [_source("wiki"), on, off]

    async def read_controls(org: str, namespace: str, names: list[str]) -> dict[str, Any]:
        asked.append(sorted(names))
        return {"notes": row(on, '{"mine_decisions": true}'), "tickets": row(off, "")}

    async def mirrors_of(org: str, namespaces: list[str], *, live_only: bool) -> dict[str, str]:
        return {}

    async def drawn_rows(org: str, namespace: str, rule: Any, mining: list[str], *_: Any) -> Any:
        drawn.append(mining)
        raise LookupError

    async def windows(sources: list[KnowledgeSource]) -> dict[str, None]:
        return {s.source_id: None for s in sources}  # none rolls

    monkeypatch.setattr(app.store, "latest_task", latest_task)
    monkeypatch.setattr(app, "list_sources", list_sources)
    monkeypatch.setattr(app, "read_controls", read_controls)
    monkeypatch.setattr(app.source_windows, "windows", windows)
    monkeypatch.setattr(app, "mirrors_of", mirrors_of)
    monkeypatch.setattr(app, "_drawn_rows", drawn_rows)
    with pytest.raises(LookupError):
        await app.draw(_input("draw"))
    assert drawn == [["wiki", "notes"]] and asked == [["notes", "tickets"]]


# --- the fleet gate -------------------------------------------------------------------------


def test_the_gate_names_the_migration_that_adds_the_table() -> None:
    made = [
        path.name
        for path in MIGRATIONS_DIR.glob("*.sql")
        if f"CREATE TABLE IF NOT EXISTS {TABLE}" in path.read_text(encoding="utf-8")
    ]
    assert made == [f"{ds.DECISION_STRATA_MIGRATION:03d}_decision_strata.sql"]


@pytest.fixture
def no_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every store call fails the test: what is checked runs before any statement."""

    async def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("a statement ran before the fleet gate")

    for name in ("insert_rows", "latest_task", "task", "items_page", "progress"):
        monkeypatch.setattr(app.store, name, refuse)
    monkeypatch.setattr(app, "list_sources", refuse)
    monkeypatch.setattr(app.leases, "holding", refuse)


@pytest.fixture
def fleet_behind(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    asked: list[int] = []

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return False

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(app, "get_client", lambda: object())
    return asked


async def test_the_gate_refuses_until_the_fleet_runs_the_migration(
    fleet_behind: list[int],
) -> None:
    with pytest.raises(OverloadedError) as e:
        await app.require_fleet()
    assert e.value.extra["reason"] == "rollout_incomplete"
    assert e.value.extra["retry_after_s"] == 30
    assert fleet_behind == [ds.DECISION_STRATA_MIGRATION]


@pytest.mark.usefixtures("no_statement")
async def test_a_draw_and_a_close_are_gated_before_any_statement(
    fleet_behind: list[int],
) -> None:
    with pytest.raises(OverloadedError):
        await app.handle_decision_sample(_input("draw"))
    for task_id in ("", "t1"):  # the latest task, and a named one
        with pytest.raises(OverloadedError):
            await app.handle_decision_sample(_input("close", task_id=task_id))
    assert fleet_behind == [ds.DECISION_STRATA_MIGRATION] * 3


# --- one task at a time ---------------------------------------------------------------------


def _task_row(state: str = "open", rule: ds.SampleRule | None = None) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "policies",
        "task_id": "t1",
        "row_kind": "task",
        "item_id": "",
        "state": state,
        "body": ds.rule_to_json(rule or _rule()),
        "expires_at": datetime(2027, 4, 1) + timedelta(days=ds.TASK_DAYS),
    }


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """The fleet runs the migration and the draw's claim is held: each claim's name, and
    whether it keeps its key until its inserts can no longer land."""
    claims: list[tuple[str, bool]] = []

    async def fleet() -> None:
        return None

    @asynccontextmanager
    async def holding(
        name: str, *, ttl_s: float, settle_writes: bool = False, **_: Any
    ) -> AsyncIterator[bool]:
        claims.append((name, settle_writes))
        yield True

    monkeypatch.setattr(app, "require_fleet", fleet)
    monkeypatch.setattr(app.leases, "holding", holding)
    return claims


async def test_a_second_draw_while_a_task_is_open_is_refused(
    held: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a draw reads whether a task is open outside its namespace's claim, or
    under a claim that a lost insert reply could release while that insert may still
    land, so a second draw would find no open task and write another."""

    async def latest_task(org: str, namespace: str) -> dict[str, Any]:
        return _task_row()

    monkeypatch.setattr(app.store, "latest_task", latest_task)
    with pytest.raises(PreconditionFailedError) as e:
        await app.draw(_input("draw"))
    assert e.value.status_code == 409
    assert (e.value.extra["reason"], e.value.extra["task_id"]) == ("task_open", "t1")
    assert held == [('decision-strata:["acme", "policies"]', True)]


async def test_a_draw_while_another_draw_holds_the_claim_answers_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fleet() -> None:
        return None

    @asynccontextmanager
    async def holding(name: str, *, ttl_s: float, **_: Any) -> AsyncIterator[bool]:
        yield False

    monkeypatch.setattr(app, "require_fleet", fleet)
    monkeypatch.setattr(app.leases, "holding", holding)
    with pytest.raises(OverloadedError) as e:
        await app.draw(_input("draw"))
    assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == ("draw_busy", 5)


@pytest.mark.parametrize("action", ["get", "close"])
async def test_a_namespace_that_never_drew_answers_none_and_writes_nothing(
    action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fleet() -> None:
        return None

    async def latest_task(org: str, namespace: str) -> None:
        return None

    async def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("nothing is written")

    monkeypatch.setattr(app, "require_fleet", fleet)
    monkeypatch.setattr(app.store, "latest_task", latest_task)
    monkeypatch.setattr(app.store, "insert_rows", refuse)
    out = await app.handle_decision_sample(_input(action))
    assert (out.state, out.task_id, out.origins, out.rule) == ("none", "", {}, None)


async def test_a_named_task_of_no_row_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def task(org: str, namespace: str, task_id: str) -> None:
        return None

    monkeypatch.setattr(app.store, "task", task)
    with pytest.raises(NotFoundError):
        await app.handle_decision_sample(_input("get", task_id="t9"))


async def test_a_close_copies_the_task_row_and_a_second_close_writes_nothing(
    held: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[dict[str, Any]] = []

    async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
        written.extend(rows)

    stored = [_task_row()]

    async def task(org: str, namespace: str, task_id: str) -> dict[str, Any]:
        return stored[-1]

    monkeypatch.setattr(app.store, "insert_rows", insert_rows)
    monkeypatch.setattr(app.store, "task", task)
    closed = await app.close(_input("close", task_id="t1"), stored[-1])
    assert written == [closed] and closed == {**stored[0], "state": "closed"}
    stored.append(closed)
    assert await app.close(_input("close", task_id="t1"), stored[-1]) is closed
    assert len(written) == 1


@pytest.mark.parametrize("action", ["close", "report"])
async def test_a_close_or_a_report_sent_a_cursor_it_refuses_writes_nothing(
    action: str, held: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a close or a report writes its row before the cursor it was sent is
    refused: the 422 would answer a write no audit row records. An item id written as a
    cursor, and one answered for another task, are each refused before any write."""
    written: list[dict[str, Any]] = []

    async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
        written.extend(rows)

    async def task(org: str, namespace: str, task_id: str) -> dict[str, Any]:
        return _task_row()

    monkeypatch.setattr(app.store, "insert_rows", insert_rows)
    monkeypatch.setattr(app.store, "task", task)
    with acting_as(principal("admin", subject="ana@example.com", namespaces=("policies",))):
        other = app.sealed_cursor(app.cursor_scope(app.SAMPLE_OP, "acme", "policies", "t2"), "a1")
        for cursor in ("a1", other):
            sent = _input(action, task_id="t1", include_items=True, cursor=cursor)
            with pytest.raises(CursorInvalidError):
                await app.handle_decision_sample(sent)
    assert written == []


# --- the draw -------------------------------------------------------------------------------


def _doc(namespace: str, uri: str, h: int, **origin: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "source_uri": uri,
        "source_name": "wiki",
        "h": h,
        **{k: origin.get(k, "") for k in ds.ORIGIN_KEYS},
    }


MEETING = {"ingested_format": "transcript"}
CHAT = {"source_kind": "slack"}


@pytest.fixture
def item_lists(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Who reads the per-item decisions of `policies`, through the real admission: the
    mirror registry (`registry`, mirror -> (namespace, live)), whether every live server
    reads a per-item decision (`ready`), whether the request may be served a mirrored copy
    (`serves`), the item each per-item decision governs from (`governs`), the items the
    caller's lists admit (`open`), whether the per-item read plan serves mirrored copies
    (`marked`, False for a request of no per-item scope), whether it went unread when
    prepared (`unread`) and whether a check of a list fails (`check_fails`). Records the
    plans prepared and the record reads of the mirror."""
    world: dict[str, Any] = {
        "registry": {MIRROR: ("policies", True)},
        "ready": True,
        "serves": True,
        "governs": {},
        "open": set(),
        "marked": True,
        "unread": False,
        "check_fails": False,
        "prepared": [],
        "records": [],
    }

    async def ready() -> bool:
        return bool(world["ready"])

    async def mirrors_of(org: str, namespaces: list[str], *, live_only: bool) -> dict[str, str]:
        return {
            mirror: ns
            for mirror, (ns, live) in sorted(world["registry"].items())
            if ns in namespaces and (live or not live_only)
        }

    async def records(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        world["records"].append((namespace, list(keys)))
        governs = world["governs"]
        return [
            SimpleNamespace(
                memory_key=k, record_json=json.dumps({"scope": "C1", "origin_item": governs[k]})
            )
            for k in keys
            if k in governs
        ]

    async def prepare(org: str, namespaces: list[str], **_: Any) -> Any:
        world["prepared"].append(list(namespaces))
        return SimpleNamespace(
            marked=world["marked"],
            failed=False,
            unread=world["unread"],
            sources={("wiki", MIRROR): "policies"},
        )

    async def admitted_copies(plan: Any, namespace: str, copies: list[tuple[str, str]]) -> list:
        if world["check_fails"]:
            plan.failed = True  # as a list read that fails marks its plan
            return []
        return [
            SimpleNamespace(document={"namespace": m, "source_uri": uri})
            for m, uri in copies
            if uri in world["open"]
        ]

    monkeypatch.setattr(decision_mirror.decision_gates, "per_item_ready", ready)
    monkeypatch.setattr(decision_mirror.mirrors, "mirrors_of", mirrors_of)
    monkeypatch.setattr(decision_mirror.source_access, "serves_copies", lambda _: world["serves"])
    monkeypatch.setattr(decision_mirror, "active_decision_records", records)
    monkeypatch.setattr(decision_mirror.source_access, "prepare", prepare)
    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)
    return world


def _head(key: str, **fields: Any) -> SimpleNamespace:
    """The extractor's live row at `key`, as `own_heads_by_ids` returns it."""
    agent, user_id, session_id = EXTRACTOR_WRITER
    row = {"sensitivity": "normal", "expires_at": None, **fields}
    return SimpleNamespace(
        memory_key=key, agent=agent, user_id=user_id, session_id=session_id, **row
    )


@pytest.fixture
def drawn(
    held: list[tuple[str, bool]], item_lists: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """A namespace with a mirror: 4 chat and 2 meeting documents of its own, one per-item
    meeting document, three mined decisions, one of whose records the caller cannot read,
    of which one is a per-item decision held in the mirror that its item's list admits the
    caller to, and links from the first meeting. `withheld` is what the draw's withhold
    term is the `sql` of, and `aliases` the keys beside its own each address is linked
    by."""
    item_lists["governs"] = {"decision:drop": "doc://p1#src"}
    item_lists["open"] = {"doc://p1#src"}
    seen: dict[str, Any] = {
        "rows": [],
        "linked_reads": [],
        "withheld": Withheld(),
        "withheld_of": [],
        "aliases": {},
        "reviews_read": [],
        # The extractor's rows the caller's label scope admits, by store and memory id.
        "heads": {
            ("policies", "m1"): _head("decision:adopt"),
            (MIRROR, "m2"): _head("decision:drop"),
            ("policies", "m3"): _head("decision:hidden"),
        },
        "heads_read": [],
    }

    async def withheld(org: str, namespaces: list[str], **_: Any) -> Withheld:
        seen["withheld_of"].append(namespaces)
        return seen["withheld"]

    async def latest_task(org: str, namespace: str) -> None:
        return None

    async def list_sources(org: str, namespace: str) -> list[KnowledgeSource]:
        return [_source("wiki"), _source("drive", "gdrive"), _source("off", mine_decisions=False)]

    async def mirrors_of(org: str, namespaces: list[str], *, live_only: bool) -> dict[str, str]:
        return {MIRROR: "policies"}

    async def mined_candidates(
        org: str, namespace: str, mirrors: list[str], **kw: Any
    ) -> list[dict]:
        seen["mined"] = ((namespace, mirrors), kw)
        stores = {namespace, kw.get("item_mirror") or namespace}
        rows = [
            {
                "origin": "meeting",
                "namespace": "policies",
                "memory_key": "decision:adopt",
                "memory_id": "m1",
                "doc_namespace": "policies",
                "source_uri": "doc://m1",
                "doc_revision": 4,
                "source_name": "wiki",
            },
            {
                "origin": "meeting",
                "namespace": MIRROR,
                "memory_key": "decision:drop",
                "memory_id": "m2",
                "doc_namespace": MIRROR,
                "source_uri": "doc://p1#src",
                "doc_revision": 2,
                "source_name": "wiki",
            },
            {
                "origin": "chat",
                "namespace": "policies",
                "memory_key": "decision:hidden",
                "memory_id": "m3",
                "doc_namespace": "policies",
                "source_uri": "doc://c1",
                "doc_revision": 1,
                "source_name": "wiki",
            },
        ]
        return [r for r in rows if r["namespace"] in stores]

    async def people_stated(org: str, refs: list[tuple[str, str]]) -> dict:
        # The caller's read returns no record of `decision:hidden`.
        stated = {
            ("policies", "decision:adopt"): {"maker": True, "owner": False, "due": True},
            (MIRROR, "decision:drop"): {"maker": False, "owner": False, "due": False},
        }
        return {ref: stated[ref] for ref in refs if ref in stated}

    async def own_heads_by_ids(org: str, namespace: str, ids: Sequence[str]) -> dict[str, Any]:
        seen["heads_read"].append((namespace, list(ids), codes_only()))
        return {i: seen["heads"][namespace, i] for i in ids if (namespace, i) in seen["heads"]}

    async def document_candidates(
        org: str, namespaces: list[str], sources: Sequence[str], **kw: Any
    ) -> list[dict[str, Any]]:
        seen["candidates"] = (namespaces, list(sources), kw)
        return [
            *(_doc("policies", f"doc://c{i}", 10 + i, **CHAT) for i in range(4)),
            _doc("policies", "doc://m1", 1, **MEETING),
            _doc("policies", "doc://m2", 20, **MEETING),
            _doc("policies-mirror", "doc://p1#src", 5, **MEETING),
            _doc("policies", "doc://dead", 0, **CHAT),
        ]

    async def revision_heads(org: str, namespace: str, uris: list[str]) -> dict:
        return {u: RevisionHead(7, 1, 10) for u in uris if u not in ("doc://dead", "doc://gone")}

    async def with_keys(org: str, refs: Sequence[Any]) -> list[Any]:
        return [
            replace(
                r, keys=(app.addresses.key(org, r.address), *seen["aliases"].get(r.address, ()))
            )
            for r in refs
        ]

    async def linked_addresses(
        org: str, namespace: str, keys: list[int], *, seed: int, per: int, terms: Any
    ) -> list[dict[str, Any]]:
        seen["linked_reads"].append((namespace, len(keys), per))
        m1 = app.addresses.key(org, "doc://m1")
        others = ["doc://c0", "doc://gone", "doc://l1", "doc://l2", "doc://l3", "doc://l4"]
        return [_link(org, m1, u) for u in others]

    async def documents_at(
        org: str, namespace: str, sources: Sequence[str], addresses: Sequence[str], **kw: Any
    ) -> list[dict[str, Any]]:
        seen["named"] = (namespace, list(sources), list(addresses), kw)
        # `doc://L1` cuts as `doc://l1` does, but is another address: its key tells it apart.
        return [_doc(namespace, uri, 0, **CHAT) for uri in [*addresses, "doc://L1"]]

    async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
        # The client takes the column list from the first row and refuses a row with others.
        assert all(r.keys() == rows[0].keys() for r in rows)
        seen["rows"].extend(rows)

    async def reviews(org: str, refs: Sequence[tuple[str, str]]) -> dict[Any, Review]:
        seen["reviews_read"].append(list(refs))
        return {ref: decision_sample.PENDING for ref in refs}

    async def get(input: DecisionSampleInput, row: dict[str, Any], *, read: Any = None) -> Any:
        return SimpleNamespace(task_id=row["task_id"], row=row, read=read)

    monkeypatch.setattr(app.copy_freshness, "withheld", withheld)
    monkeypatch.setattr(app.store, "latest_task", latest_task)
    monkeypatch.setattr(app, "list_sources", list_sources)
    monkeypatch.setattr(app, "mirrors_of", mirrors_of)
    monkeypatch.setattr(app.decision_sample, "mined_candidates", mined_candidates)
    monkeypatch.setattr(app.decision_sample, "people_stated", people_stated)
    monkeypatch.setattr(app.store, "document_candidates", document_candidates)
    monkeypatch.setattr(app.decision_sample, "own_heads_by_ids", own_heads_by_ids)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.item_links_read, "with_keys", with_keys)
    monkeypatch.setattr(app.store, "linked_addresses", linked_addresses)
    monkeypatch.setattr(app.store, "documents_at", documents_at)
    monkeypatch.setattr(app.store, "insert_rows", insert_rows)
    monkeypatch.setattr(app.decision_sample, "reviews", reviews)
    monkeypatch.setattr(app, "get", get)
    return seen


def _link(org: str, end_key: int, other: str) -> dict[str, Any]:
    return {"end_key": end_key, "other_key": app.addresses.key(org, other), "other_address": other}


def _items(rows: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [r for r in rows if r["row_kind"] == "item" and r["item_kind"] == kind]


async def test_a_draw_writes_the_task_then_each_origin_by_its_own_share(
    drawn: dict[str, Any],
) -> None:
    rule = SampleRuleIn(origins=["meeting", "chat"], documents_per_origin=2, seed=11)
    out = await app.draw(_input("draw", rule=rule))
    task, *items = drawn["rows"]
    assert out.task_id == task["task_id"] and out.row is task
    assert (task["row_kind"], task["state"], task["item_id"]) == ("task", "open", "")
    assert ds.rule_from_json(task["body"]).seed == 11
    assert all(r["task_id"] == task["task_id"] and r["labeller"] == "" for r in items)
    # Only the namespace's mining sources that keep no rolling window are read.
    namespaces, sources, kw = drawn["candidates"]
    assert (namespaces, sources) == (["policies", "policies-mirror"], ["wiki"])
    assert (kw["seed"], kw["per"]) == (11, 2)
    # Decisions of the namespace and of its live mirror, which holds those mined from its
    # per-item items, first said in it or in its mirror.
    assert drawn["mined"][0] == ("policies", [MIRROR])
    assert drawn["mined"][1]["item_mirror"] == MIRROR
    assert drawn["mined"][1]["sources"] == ["wiki"]
    assert drawn["mined"][1]["origins"] == ("meeting", "chat")

    sampled = [r for r in _items(drawn["rows"], "labelling") if r["set_id"] == r["item_id"]]
    # Each origin its first two in the hash order, the per-item meeting among them. The
    # first chat holds no live document: it is left out and nothing takes its place, so
    # the sample stays the rule's.
    assert [(r["origin"], r["source_uri"]) for r in sampled] == [
        ("meeting", "doc://m1"),
        ("meeting", "doc://p1#src"),
        ("chat", "doc://c0"),
    ]
    assert [r["per_item"] for r in sampled] == [0, 1, 0]
    assert {r["revision"] for r in sampled} == {7}


async def test_every_row_of_a_draw_names_every_column(drawn: dict[str, Any]) -> None:
    """Fails when a task, labelling or precision row leaves out a column another row of
    the same insert names, which the client refuses."""
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=2, seed=11)))
    rows = drawn["rows"]
    assert {r["row_kind"] for r in rows} == {"task", "item"}
    assert {r["item_kind"] for r in rows} == {"", "precision", "labelling"}
    assert all(r.keys() == {"org", "namespace", *app.store.COLUMNS} for r in rows)


async def test_an_origin_with_fewer_documents_than_asked_draws_what_it_holds(
    drawn: dict[str, Any],
) -> None:
    rule = SampleRuleIn(origins=["chat"], documents_per_origin=5, linked=False, seed=1)
    await app.draw(_input("draw", rule=rule))
    chats = [r["source_uri"] for r in _items(drawn["rows"], "labelling")]
    assert chats == ["doc://c0", "doc://c1", "doc://c2", "doc://c3"]
    assert drawn["linked_reads"] == []


async def test_a_sampled_document_takes_its_linked_documents_into_its_set(
    drawn: dict[str, Any],
) -> None:
    rule = SampleRuleIn(origins=["meeting", "chat"], documents_per_origin=2, seed=11)
    await app.draw(_input("draw", rule=rule))
    labelling = _items(drawn["rows"], "labelling")
    m1 = next(r for r in labelling if r["source_uri"] == "doc://m1")
    linked = [r for r in labelling if r["set_id"] == m1["item_id"] and r is not m1]
    # c0 is drawn already and `gone` is not live: the next three join, l4 does not.
    assert [r["source_uri"] for r in linked] == ["doc://l1", "doc://l2", "doc://l3"]
    assert all(r["per_item"] == 0 and r["item_namespace"] == "policies" for r in linked)
    # A per-item document is drawn alone; only the namespace's own are followed.
    assert drawn["linked_reads"] == [("policies", 2, app.LINKS_READ)]
    p1 = next(r for r in labelling if r["source_uri"] == "doc://p1#src")
    assert p1["set_id"] == p1["item_id"]
    assert drawn["named"][:2] == ("policies", ["wiki"])


async def test_a_sampled_document_is_followed_at_every_key_a_link_names_it_by(
    drawn: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a sampled document's links are read at its own address key alone: a
    link that names it at the address it moved from, which its alias keeps, would never
    be followed."""
    moved_from = app.addresses.key("acme", "doc://m1-before")
    drawn["aliases"] = {"doc://m1": (moved_from,)}
    asked: list[list[int]] = []

    async def linked_addresses(org: str, namespace: str, keys: list[int], **_: Any) -> list:
        asked.append(keys)
        return [_link(org, moved_from, "doc://l1")]

    monkeypatch.setattr(app.store, "linked_addresses", linked_addresses)
    rule = SampleRuleIn(origins=["meeting"], documents_per_origin=1, seed=11)
    await app.draw(_input("draw", rule=rule))
    m1, *linked = _items(drawn["rows"], "labelling")
    assert m1["source_uri"] == "doc://m1" and moved_from in asked[0]
    assert [(r["source_uri"], r["set_id"]) for r in linked] == [("doc://l1", m1["item_id"])]


async def test_every_document_read_of_a_draw_takes_its_withhold_term(
    drawn: dict[str, Any],
) -> None:
    """Fails when a document read of a draw leaves out no copy a read of the namespace
    withholds: the task would name a copy whose source went unverified."""
    held = Withheld(pairs=frozenset({("policies", "0" * 36)}))
    drawn["withheld"] = held
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=2, seed=11)))
    # The first read is the draw's own term; the head reads after it ask theirs.
    assert drawn["withheld_of"][0] == ["policies", "policies-mirror"]
    assert drawn["mined"][1]["exclude"] == held.sql
    assert drawn["candidates"][2]["exclude"] == held.sql
    assert drawn["named"][3] == {"exclude": held.sql}


async def test_a_linked_document_is_found_at_any_spelling_of_its_address(
    drawn: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document stored at another spelling of a link's canonical address is
    not joined to the set, or one that only looks alike is."""
    page = "https://wiki.example.com/Runbook"

    async def linked_addresses(org: str, namespace: str, keys: list[int], **_: Any) -> list:
        return [_link(org, app.addresses.key(org, "doc://m1"), page)]

    async def documents_at(
        org: str, namespace: str, sources: Sequence[str], addresses: Sequence[str], **_: Any
    ) -> list[dict[str, Any]]:
        assert list(addresses) == [page]
        # Host case and a fragment are spellings of the page; the path's case is not.
        stored = ["HTTPS://Wiki.Example.com/Runbook#steps", "https://wiki.example.com/runbook"]
        return [_doc(namespace, uri, 0, **CHAT) for uri in stored]

    monkeypatch.setattr(app.store, "linked_addresses", linked_addresses)
    monkeypatch.setattr(app.store, "documents_at", documents_at)
    rule = SampleRuleIn(origins=["meeting"], documents_per_origin=1, seed=11)
    await app.draw(_input("draw", rule=rule))
    m1, *linked = _items(drawn["rows"], "labelling")
    assert m1["source_uri"] == "doc://m1"
    assert [(r["source_uri"], r["set_id"], r["origin"]) for r in linked] == [
        ("HTTPS://Wiki.Example.com/Runbook#steps", m1["item_id"], "chat")
    ]


async def test_a_sampled_document_no_link_names_reads_no_document(
    drawn: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a draw whose sampled documents hold no link reads documents for their
    sets."""

    async def linked_addresses(*_: Any, **__: Any) -> list:
        return []

    async def documents_at(*_: Any, **__: Any) -> list:
        raise AssertionError("no link names a document")

    monkeypatch.setattr(app.store, "linked_addresses", linked_addresses)
    monkeypatch.setattr(app.store, "documents_at", documents_at)
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=2, seed=11)))
    assert {r["set_id"] for r in _items(drawn["rows"], "labelling")} == {
        r["item_id"] for r in _items(drawn["rows"], "labelling")
    }


async def test_a_precision_item_names_the_document_it_was_first_said_in(
    drawn: dict[str, Any],
) -> None:
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
    # The decision whose record the caller's read does not return is left out: a draw
    # records what a record states only for a record its caller reads.
    adopt, drop = _items(drawn["rows"], "precision")
    assert (adopt["item_namespace"], adopt["source_uri"], adopt["revision"]) == (
        "policies",
        "doc://m1",
        4,
    )
    assert json.loads(adopt["body"]) == {"maker": True, "owner": False, "due": True}
    assert (adopt["memory_id"], adopt["memory_key"], adopt["per_item"]) == (
        "m1",
        "decision:adopt",
        0,
    )
    # A per-item decision, held in the mirror its item is in: a removal there reaches it,
    # and its review is the one read there, which the stored figures do not count.
    assert (drop["item_namespace"], drop["per_item"]) == (MIRROR, 1)
    reviews = app.Reviews("policies", MIRROR, {(MIRROR, "m2"): Review("wrong")})
    assert (reviews.of(drop), reviews.of(drop, stored=True)) == (
        Review("wrong"),
        Review("pending"),
    )
    assert json.loads(drop["body"]) == {"maker": False, "owner": False, "due": False}
    assert not _items(drawn["rows"], "labelling")


@pytest.mark.parametrize("unserved", ["label", "retention", "new_id"])
@pytest.mark.parametrize(
    ("store", "memory_id", "key", "left"),
    [
        ("policies", "m1", "decision:adopt", "decision:drop"),
        (MIRROR, "m2", "decision:drop", "decision:adopt"),
    ],
)
async def test_a_decision_whose_own_row_the_caller_is_not_served_is_not_drawn(
    drawn: dict[str, Any], store: str, memory_id: str, key: str, left: str, unserved: str
) -> None:
    """Fails when the draw asks only whether the caller reads the active record of a
    decision's key (`people_stated`, which answers for both keys here), as another
    writer's record may be, and not whether it reads the extractor's row the item names:
    the task would count and name a decision every listing of it hides from the drawer."""
    if unserved == "label":
        del drawn["heads"][store, memory_id]
    elif unserved == "retention":
        drawn["heads"][store, memory_id] = _head(
            key, sensitivity="high", expires_at=datetime(2020, 1, 1)
        )
    else:
        drawn["heads"][store, memory_id] = _head("decision:other")
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
    assert [r["memory_key"] for r in _items(drawn["rows"], "precision")] == [left]
    assert key not in json.dumps(drawn["rows"], default=str)


async def test_a_draw_reads_the_mirrors_rows_as_private_work_once_admitted(
    drawn: dict[str, Any], item_lists: dict[str, Any]
) -> None:
    """Fails when the read of a sampled row the mirror stores counts in the draw's
    statements, or is made for a candidate the caller's list refuses."""
    rule = SampleRuleIn(documents_per_origin=0, seed=3)
    await app.draw(_input("draw", rule=rule))
    own = ("policies", ["m1", "m3"], False)
    assert drawn["heads_read"] == [own, (MIRROR, ["m2"], True)]
    drawn["heads_read"].clear()
    item_lists["open"] = set()
    await app.draw(_input("draw", rule=rule))
    assert drawn["heads_read"] == [own]


async def test_a_per_item_decision_in_the_live_mirror_is_drawn_through_its_admission(
    drawn: dict[str, Any], item_lists: dict[str, Any]
) -> None:
    """Fails when a draw reads the namespace's own decisions alone, so a collection whose
    decisions are all per-item draws none of them, or draws a per-item decision without
    asking the current list of the item it governs from under the collection's per-item
    read plan."""
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
    assert drawn["mined"][1]["item_mirror"] == MIRROR
    per_item = [r for r in _items(drawn["rows"], "precision") if r["per_item"]]
    assert [(r["memory_key"], r["memory_id"], r["item_namespace"]) for r in per_item] == [
        ("decision:drop", "m2", MIRROR)
    ]
    # The draw's admission, then the answer's count of the drawn items, each with its plan.
    assert item_lists["prepared"] == [["policies"], ["policies"]]
    assert item_lists["records"] == [
        (MIRROR, ["decision:drop"]),
        (MIRROR, ["decision:adopt", "decision:drop"]),
    ]


@pytest.mark.parametrize("refused", ["list", "unscoped", "copies"])
async def test_a_per_item_decision_the_caller_is_not_admitted_to_is_never_drawn(
    drawn: dict[str, Any], item_lists: dict[str, Any], refused: str
) -> None:
    """Fails when a draw records a per-item decision whose governing item's list does not
    admit the caller, or one drawn for a request whose per-item scope admits no item, or
    for one that may be served no mirrored copy: the task would name a decision of an
    item the caller may not read."""
    if refused == "list":
        item_lists["open"] = set()
    elif refused == "unscoped":
        item_lists["marked"] = False
    else:
        item_lists["serves"] = False
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
    assert [r["memory_key"] for r in _items(drawn["rows"], "precision")] == ["decision:adopt"]
    # Refused by its list once asked; with no admission to ask, the mirror is not read for
    # the candidate. The answer's count of the drawn items prepares its own plan.
    assert drawn["mined"][1]["item_mirror"] == (MIRROR if refused == "list" else "")
    asked = [key for _, keys in item_lists["records"] for key in keys]
    assert ("decision:drop" in asked) is (refused == "list")
    assert item_lists["prepared"] == ([] if refused == "copies" else [["policies"]] * 2)


@pytest.mark.parametrize("failed", ["prepared", "checked"])
async def test_a_draw_whose_lists_cannot_be_read_is_refused_and_writes_nothing(
    drawn: dict[str, Any], item_lists: dict[str, Any], failed: str
) -> None:
    """Fails when a draw whose per-item read plan went unread, or whose check of a list
    failed, fills the per-item decisions' share from the namespace's own and records the
    task: the same seed on the same data would draw other items once the lists read."""
    if failed == "prepared":
        item_lists["unread"] = True
    else:
        item_lists["check_fails"] = True
    with pytest.raises(BackendUnavailableError) as refused:
        await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
    extra = refused.value.extra
    assert (extra["reason"], extra["retry_after_s"], extra["retryable"]) == (
        "mirror_unread",
        5,
        True,
    )
    assert drawn["rows"] == []
    # Unread when prepared: refused before the candidates are read.
    assert ("mined" in drawn) is (failed == "checked")


@pytest.mark.parametrize("failed", ["plan", "check"])
async def test_a_draw_whose_answer_cannot_count_its_items_is_refused_and_writes_nothing(
    drawn: dict[str, Any],
    item_lists: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    failed: str,
) -> None:
    """A request whose per-item scope serves no copy draws no decision the mirror stores,
    yet the answer reads the drawn decisions' reviews under a counting plan of its own
    (`caller_reviews`), which checks whether a narrowing moved one into the mirror. Fails
    when that plan went unread, or its check failed, and the task is stored anyway: the
    503 would come after the insert, and a resend would answer `task_open`. Fails too
    when it answers otherwise than the draw's own check of those lists does
    (`mirror_unread`)."""
    item_lists["marked"] = False  # the draw's own admission opens no mirror
    if failed == "plan":
        item_lists["unread"] = True
    else:
        item_lists["governs"]["decision:adopt"] = "doc://p1#src"  # narrowed into the mirror
        item_lists["check_fails"] = True

    async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
        return [r for r in drawn["rows"] if r["row_kind"] == "item"]

    async def stored_report(org: str, namespace: str, task_id: str) -> None:
        return None

    monkeypatch.setattr(app.store, "progress", progress)
    monkeypatch.setattr(app.store, "stored_report", stored_report)
    monkeypatch.setattr(app, "get", STRATA_GET)
    with pytest.raises(BackendUnavailableError) as refused:
        await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
    assert drawn["rows"] == []
    extra = refused.value.extra
    assert (extra["reason"], extra["retry_after_s"], extra["retryable"]) == (
        "mirror_unread",
        5,
        True,
    )


async def test_a_drawer_its_list_refuses_reads_as_one_with_no_candidate_in_the_mirror(
    drawn: dict[str, Any], item_lists: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check of a candidate the mirror stores that the caller's list
    refuses counts in the draw's statements (`Server-Timing`), or when the draw's
    statements carry another tag than with no candidate there: either would tell a list's
    refusal from a mirror that holds no candidate of that origin. The check's own
    statements carry a tag scoped to it (`tests/unit/test_source_documents.py`)."""
    from server.core.ch import current_query_tag, query_tag
    from server.core.diagnostics import codes_only

    item_lists["open"] = set()  # the list of `decision:drop`'s item refuses the caller
    statements: list[tuple[str, bool, str]] = []

    def noted(owner: Any, name: str) -> None:
        inner = getattr(owner, name)

        async def call(*args: Any, **kw: Any) -> Any:
            statements.append((name, codes_only(), current_query_tag()))
            return await inner(*args, **kw)

        monkeypatch.setattr(owner, name, call)

    for owner, name in (
        (decision_mirror, "active_decision_records"),
        (app.decision_sample, "mined_candidates"),
        (app.decision_sample, "people_stated"),
        (app.decision_sample, "own_heads_by_ids"),
        (app.decision_sample, "reviews"),
        (app.store, "insert_rows"),
    ):
        noted(owner, name)
    check = decision_mirror.source_documents.admitted_copies
    checks: list[str] = []

    async def admitted_copies(*args: Any) -> Any:
        checks.append(current_query_tag())
        return await check(*args)

    monkeypatch.setattr(decision_mirror.source_documents, "admitted_copies", admitted_copies)

    async def drawn_statements() -> list[tuple[str, str]]:
        statements.clear()
        with query_tag("knowledge.suites.decision_sample r1"):
            await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
        return [(name, tag) for name, private, tag in statements if not private]

    refused = await drawn_statements()
    # The candidate's record was read and its item's list asked, both as private work.
    assert ("active_decision_records", True, "knowledge.suites.decision_sample r1") in statements
    assert checks == ["knowledge.suites.decision_sample r1"]
    assert [r["memory_key"] for r in _items(drawn["rows"], "precision")] == ["decision:adopt"]
    mined = app.decision_sample.mined_candidates

    async def no_mirror_candidate(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        return [r for r in await mined(*args, **kw) if r["namespace"] != MIRROR]

    monkeypatch.setattr(app.decision_sample, "mined_candidates", no_mirror_candidate)
    none_there = await drawn_statements()
    assert checks == ["knowledge.suites.decision_sample r1"], "no list asked"
    assert [name for name, _ in refused] == [name for name, _ in none_there]
    assert refused == none_there


async def test_a_draw_with_no_precision_share_never_asks_the_lists(
    drawn: dict[str, Any], item_lists: dict[str, Any]
) -> None:
    """Fails when a draw of documents alone is refused `mirror_unread` while the per-item
    lists cannot be read: it draws no decision, so no list decides anything it draws."""
    item_lists["unread"] = True
    rule = SampleRuleIn(origins=["meeting", "chat"], precision_per_origin=0, seed=11)
    await app.draw(_input("draw", rule=rule))
    assert _items(drawn["rows"], "labelling") and not _items(drawn["rows"], "precision")
    assert "mined" not in drawn and item_lists["prepared"] == []


async def test_a_decision_moved_from_the_mirror_is_drawn_as_the_namespaces(
    drawn: dict[str, Any], item_lists: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when where a sampled decision is stored is taken from the document it was
    first said in: a decision moved from the mirror into the namespace, which keeps its id,
    key and edges naming the mirror's copy, would be judged by the copy's list at the draw
    and its review read in the mirror, which no longer holds it, so it would never count."""
    moved = {
        "origin": "meeting",
        "namespace": "policies",
        "memory_key": "decision:moved",
        "memory_id": "m4",
        "doc_namespace": MIRROR,
        "source_uri": "doc://p2#src",
        "doc_revision": 3,
        "source_name": "wiki",
    }
    asked: list[list[tuple[str, str]]] = []

    async def mined_candidates(*_: Any, **kw: Any) -> list[dict[str, Any]]:
        drawn["mined"] = ((), kw)
        return [moved]

    async def people_stated(org: str, refs: list[tuple[str, str]]) -> dict:
        asked.append(list(refs))
        return {ref: {"maker": True, "owner": False, "due": False} for ref in refs}

    drawn["heads"]["policies", "m4"] = _head("decision:moved")
    monkeypatch.setattr(app.decision_sample, "mined_candidates", mined_candidates)
    monkeypatch.setattr(app.decision_sample, "people_stated", people_stated)
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
    (item,) = _items(drawn["rows"], "precision")
    # Its record is read in the namespace, and no list is asked: it is the namespace's.
    assert asked == [[("policies", "decision:moved")]] and item_lists["records"] == []
    assert item["item_id"] == ds.sampled_id(
        item["task_id"], "precision", "policies", "decision:moved"
    )
    # Its item is the mirror's copy it was first said in; its review is the namespace's.
    assert (item["item_namespace"], item["per_item"], item["memory_id"]) == (MIRROR, 1, "m4")
    reviews = {("policies", "m4"): Review("correct"), (MIRROR, "m4"): Review("pending")}
    assert app.Reviews("policies", MIRROR, reviews).of(item) == Review("correct")


@pytest.mark.parametrize(
    ("registry", "ready"),
    [
        ({MIRROR: ("policies", False)}, True),
        ({MIRROR: ("policies", True), f"{MIRROR}-2": ("policies", True)}, True),
        ({MIRROR: ("policies", True)}, False),
    ],
    ids=["retired", "several-live", "rollout"],
)
async def test_a_mirror_that_is_not_the_one_live_mirror_is_not_read_for_decisions(
    drawn: dict[str, Any], item_lists: dict[str, Any], registry: dict[str, Any], ready: bool
) -> None:
    """Fails when a draw reads the decisions of a mirror written deleted, or of one of
    several live mirrors, which no per-item read binds, or of any mirror before every live
    server reads a per-item decision: it would draw decisions no read of the namespace
    serves."""
    item_lists["registry"], item_lists["ready"] = registry, ready
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
    assert drawn["mined"][1]["item_mirror"] == ""
    assert [r["memory_key"] for r in _items(drawn["rows"], "precision")] == ["decision:adopt"]
    assert (item_lists["prepared"], item_lists["records"]) == ([], [])


async def test_a_drawn_per_item_decision_reviewed_counts_only_for_a_caller_its_list_admits(
    drawn: dict[str, Any], item_lists: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A per-item decision drawn into the precision sample is reviewed through
    `decision.review`, which finds it in the mirror for a writer of the collection the
    item's list admits and stores the review there. Fails when the review cannot reach the
    drawn decision, is stored anywhere but the mirror, counts in the stored report, or
    counts in no report's answer or progress to a caller the item's list admits; when it
    counts in the answer or progress of a caller the list refuses; or when that caller's
    `decision.review` of the decision answers anything but a missing decision."""
    drawn_by_stub = app.decision_sample.mined_candidates

    async def mined_candidates(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        # The review store keys records by a UUID: the per-item decision carries one.
        found = await drawn_by_stub(*args, **kw)
        return [r | {"memory_id": MID} if r["namespace"] == MIRROR else r for r in found]

    drawn["heads"][MIRROR, MID] = _head("decision:drop")
    monkeypatch.setattr(app.decision_sample, "mined_candidates", mined_candidates)
    await app.draw(_input("draw", rule=SampleRuleIn(documents_per_origin=0, seed=3)))
    (task,) = [r for r in drawn["rows"] if r["row_kind"] == "task"]
    (item,) = [r for r in _items(drawn["rows"], "precision") if r["per_item"]]
    assert (item["memory_id"], item["memory_key"], item["item_namespace"]) == (
        MID,
        "decision:drop",
        MIRROR,
    )

    # decision.review, its store reads and writes held by the review tests' fakes: the
    # decision is the mirror's row, which no token reads, and the collection holds no row
    # at its id, so the review finds it through the collection's live mirror.
    op = _Op(_World(monkeypatch), monkeypatch)
    op.held.clear()
    op.world.heads[MID] = review_decision(org="acme", namespace=MIRROR, memory_key="decision:drop")
    inserted: list[dict[str, Any]] = []
    insert_records = dr.store.insert_records

    async def kept_records(rows: Sequence[dict[str, Any]], **kw: Any) -> None:
        inserted.extend(dict(r) for r in rows)
        await insert_records(rows, **kw)

    monkeypatch.setattr(dr.store, "insert_records", kept_records)

    async def collection_of_id(org: str, memory_id: str) -> tuple[str, str] | None:
        return ("policies", MIRROR) if memory_id == MID else None

    async def active_record(head: Any) -> ActiveRecord:
        record = {"scope": "C1", "origin_item": "doc://p1#src"}
        return ActiveRecord("r1", record, People(), head.agent, 1, "")

    monkeypatch.setattr(dr.decision_mirror, "collection_of_id", collection_of_id)
    monkeypatch.setattr(dr, "_active_record", active_record)
    review = DecisionReviewInput(
        org="acme", namespace="policies", memory_id=MID, action="confirm", if_match_sha256=SHA
    )

    async def reviewed() -> Any:
        try:
            review_as(BEN)
            with (
                request_work.bind(request_work.RequestWork()),
                per_item_scope.bound(per_item_scope.PerItemScope(Items.ADMITTED, Rows.ADMITTED)),
            ):
                return await dr.handle_decision_review(review)
        finally:
            set_current_auth(None)

    out = await reviewed()
    assert (out.namespace, out.review_rule, out.changed) == ("policies", "writer", True)
    assert [(r.memory_id, r.action, r.actor) for r in op.world.records] == [(MID, "confirm", BEN)]
    assert [(r["namespace"], r["memory_id"]) for r in inserted] == [(MIRROR, MID)]

    # The report: the review is read where the decision is stored, the mirror.
    async def task_sets(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
        return [r for r in drawn["rows"] if r["row_kind"] == "item"]

    async def heads_by_ids(org: str, namespace: str, ids: Sequence[str]) -> dict[str, Any]:
        heads = op.world.heads
        return {i: heads[i] for i in ids if i in heads and heads[i].namespace == namespace}

    async def no_mined_on(org: str, namespace: str, items: Any) -> list[Any]:
        return []  # no labelled document

    monkeypatch.setattr(app.store, "task_sets", task_sets)
    monkeypatch.setattr(app.decision_sample, "own_heads_by_ids", heads_by_ids)
    monkeypatch.setattr(app.decision_sample, "mined_on_items", no_mined_on)
    monkeypatch.setattr(app.decision_sample, "reviews", REVIEWS)
    monkeypatch.setattr(app, "get", STRATA_GET)

    admitted = await app.report(_input("report"), task)
    precision = admitted.figures["meeting"].decision_precision
    assert (precision.hits, precision.n, admitted.caller_counted) == (1, 1, 1)
    assert admitted.origins["meeting"].precision_reviewed == 1
    item_lists["open"] = set()  # the item's list refuses the next caller
    refused = await app.report(_input("report"), task)
    assert refused.figures["meeting"].decision_precision.n == 0
    assert (refused.by_source, refused.caller_counted) == ({}, 0)
    assert refused.origins["meeting"].precision_reviewed == 0
    stored = [json.loads(r["body"]) for r in drawn["rows"] if r["row_kind"] == "report"]
    assert [body["figures"]["meeting"]["decision_precision"]["n"] for body in stored] == [0, 0]
    # The refused caller's own review of the decision answers as for an id nobody holds.
    with pytest.raises(NotFoundError):
        await reviewed()
    assert [(r.memory_id, r.action) for r in op.world.records] == [(MID, "confirm")]


async def test_the_candidate_read_takes_the_live_mirror_beside_the_namespace() -> None:
    """Fails when the candidate read is not asked for the live mirror's decisions beside
    the namespace's, which leaves out every per-item decision, or is asked for a mirror's
    when it is given none. What the statement draws is `test_decision_strata_sql`'s."""
    asked: list[dict[str, Any]] = []

    class Client:
        async def query_all(self, sql: str, params: Any, **_: Any) -> list[dict[str, Any]]:
            asked.append(dict(params))
            return []

    kw: dict[str, Any] = {
        "origins": ["meeting"],
        "per_origin": 5,
        "seed": 1,
        "since": datetime(2027, 1, 1),
        "until": datetime(2027, 3, 31),
        "sources": ["wiki"],
        "ch": Client(),
    }
    await sample_store.mined_candidates("acme", "policies", [MIRROR], item_mirror=MIRROR, **kw)
    await sample_store.mined_candidates("acme", "policies", [MIRROR], **kw)
    assert [params["stores"] for params in asked] == [["policies", MIRROR], ["policies"]]


async def test_the_people_a_record_states_are_read_for_each_record_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a key whose record the caller's read does not return reads as a record
    that states no one, which a draw would store, or when a field the miner did not state
    itself reads as stated."""
    asked: list[tuple[str, list[str]]] = []
    stated = {
        "decision_maker": "Ada",
        "decision_maker_basis": "stated",
        "owner": "Bob",
        "owner_basis": "asserted",
        "due": "2027-02-01",
        "due_basis": "field",
    }

    async def active_decision_records(
        org: str, namespace: str, keys: list[str], *, own_rows: bool = False
    ) -> list:
        assert own_rows, "the namespace's own records alone"
        asked.append((namespace, keys))
        at = datetime(2027, 1, 5)
        mined = (EXTRACTOR_AGENT, "-", "-")
        return [
            DecisionRecord("decision:adopt", json.dumps(stated), at, False, "r1", mined),
            DecisionRecord("decision:revised", json.dumps(stated), at, False, "r2", ("ada",) * 3),
        ]

    monkeypatch.setattr(decision_sample.records, "active_decision_records", active_decision_records)
    keys = ["decision:adopt", "decision:revised", "decision:hidden"]
    out = await decision_sample.people_stated("acme", [("policies", k) for k in keys])
    assert asked == [("policies", keys)]
    assert out == {
        ("policies", "decision:adopt"): {"maker": True, "owner": False, "due": True},
        ("policies", "decision:revised"): {"maker": False, "owner": False, "due": False},
    }


async def test_a_report_counts_no_mined_decision_whose_record_the_caller_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a decision whose active record the caller's read does not return is
    scored, with no people: it would count as found and as a missed owner, and its
    existence would show in figures the caller reads, though the draw leaves it out."""
    quotes = json.dumps([{"text": "We adopt it.", "char_start": 0, "char_end": 12}])

    async def edges_on_items(org: str, namespaces: Sequence[str], items: Any) -> list:
        return [
            {
                "namespace": "policies",
                "memory_key": key,
                "memory_id": f"id-{key}",
                "version": 1,
                "doc_namespace": "policies",
                "source_uri": "doc://a",
                "quotes": quotes,
            }
            for key in ("decision:adopt", "decision:hidden")
        ]

    async def active_decision_records(
        org: str, namespace: str, keys: list[str], *, own_rows: bool = False
    ) -> list:
        assert own_rows, "the namespace's own records alone"
        mined = (EXTRACTOR_AGENT, "-", "-")
        at = datetime(2027, 1, 5)
        return [DecisionRecord("decision:adopt", "{}", at, False, "r1", mined)]

    async def judged_record_labels(org: str, namespace: str, keys: list[str]) -> dict:
        return {
            "decision:adopt": JudgedRecord("r1", False),
            "decision:hidden": JudgedRecord("r2", False),
        }

    monkeypatch.setattr(decision_sample, "edges_on_items", edges_on_items)
    monkeypatch.setattr(decision_sample.records, "active_decision_records", active_decision_records)
    monkeypatch.setattr(decision_sample.records, "judged_record_labels", judged_record_labels)
    found = await decision_sample.mined_on_items("acme", "policies", [("policies", "doc://a", 3)])
    assert [(d.memory_key, d.quotes) for d in found] == [
        ("decision:adopt", (("policies", "doc://a", 0, 12),))
    ]


# --- get ------------------------------------------------------------------------------------


def _item(item_id: str, uri: str, per_item: int = 0, kind: str = "labelling") -> dict:
    return {
        "item_id": item_id,
        "item_kind": kind,
        "origin": "meeting",
        "item_namespace": "policies-mirror" if per_item else "policies",
        "source_uri": uri,
        "revision": 3,
        "set_id": item_id,
        "per_item": per_item,
        "memory_id": "",
        "memory_key": "",
    }


MINED = (EXTRACTOR_AGENT, "-", "-")


def _decision(item_id: str, key: str, uri: str = "doc://a", per_item: int = 0) -> dict[str, Any]:
    """A precision item that sampled the extractor's decision of `key`, `id-<key>`."""
    item = _item(item_id, uri, per_item, kind="precision")
    return {**item, "memory_key": key, "memory_id": f"id-{key}"}


@pytest.fixture
def task_store(item_lists: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A task of three items: one of the namespace and two per-item ones, of which the
    reader's label condition admits the first's document and its access list the copy at
    `doc://p1`. The extractor's live row at each key is stored in the namespace `stored`
    names (any namespace read, by default), holds `id-<key>` unless `live` names another
    id (None: no live row), carries the removals `removed` names and is a `high` row
    expiring at the time `high` names, or a row of no level expiring at the time
    `expires` names; the reader holds every removal but those of `unheld`. Each key's
    active decision record is the extractor's unless `writer` names another; a per-item
    decision's governing item and the items the reader's lists admit are
    `item_lists`'."""
    seen: dict[str, Any] = {
        "labelled": [],
        "known": [],
        "hidden": set(),
        "writer": {},
        "stored": {},
        "live": {},
        "removed": {},
        "high": {},
        "expires": {},
        "unheld": (),
    }
    page = [
        _item("a1", "doc://a"),
        _item("b2", "doc://p1#src", per_item=1),
        _item("c3", "doc://p2#src", per_item=1),
    ]

    async def items_page(
        org: str, namespace: str, task_id: str, *, after: str, limit: int
    ) -> list[dict[str, Any]]:
        seen["page"] = (after, limit)
        return [r for r in page if r["item_id"] > after][:limit]

    async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
        # Three sampled decisions, set a1 with two linked documents, one of them gone, and
        # the mirror's two documents, each drawn alone.
        decisions = [
            _item(f"p{n}", "doc://a", kind="precision") | {"memory_id": f"m{n}"} for n in (1, 2, 3)
        ]
        linked = [
            _item("l2", "doc://gone") | {"set_id": "a1"},
            _item("l3", "doc://b") | {"set_id": "a1"},
        ]
        items = [*decisions, *page, *linked]

        def mark(row_kind: str, item: str, who: str, state: str = "", s: int = 0) -> dict:
            return {
                "row_kind": row_kind,
                "item_id": item,
                "set_id": "a1",
                "origin": "meeting",
                "item_kind": "labelling",
                "labeller": who,
                "state": state,
                "ts": datetime(2027, 4, 2, 9, 0, s, tzinfo=UTC),
            }

        # Two hold set a1 (items a1, l2) to label it and a third to adjudicate it; both
        # labellers labelled a1 alone, and the third adjudicated it.
        return [
            *({"row_kind": "item", **r} for r in items),
            *(mark("claim", i, w, "held", n) for n, w in enumerate("xy") for i in ("a1", "l2")),
            *(mark("claim", i, "z", "adjudicating", 2) for i in ("a1", "l2")),
            mark("label", "a1", "x"),
            mark("label", "a1", "y"),
            mark("label", "l2", "x"),
            mark("adjudication", "a1", "z"),
        ]

    async def revision_heads(org: str, namespace: str, uris: list[str]) -> dict:
        return {u: RevisionHead(3, 1, 10) for u in uris if u != "doc://gone"}

    async def admitted_at(org: str, addresses: list[tuple[str, str]]) -> set[tuple[str, str]]:
        seen["labelled"].append(list(addresses))
        return {a for a in addresses if a not in seen["hidden"]}

    async def known_documents(
        org: str, namespace: str, targets: list[tuple[str, str]], *, publish: bool
    ) -> set[tuple[str, str]]:
        seen["known"].append((namespace, list(targets), publish))
        return {t for t in targets if t[0] == "doc://p1" or t[0].startswith("doc://issues/")}

    async def active_decision_records(
        org: str, namespace: str, keys: list[str], *, own_rows: bool = False
    ) -> list:
        assert own_rows, "the namespace's own records alone"
        seen.setdefault("records", []).append((namespace, keys))
        at = datetime(2027, 1, 5)
        return [DecisionRecord(k, "{}", at, False, k, seen["writer"].get(k, MINED)) for k in keys]

    async def own_heads_by_ids(org: str, namespace: str, ids: Sequence[str], **_: Any):
        # The store's read of the namespace's own heads, each kept as the caller's label
        # admits it.
        seen.setdefault("heads", []).append((namespace, list(ids)))
        label = label_scope.without_shadows(await label_scope.scope(org, [namespace]))
        out: dict[str, SimpleNamespace] = {}
        for mid in ids:
            key = mid.removeprefix("id-")
            if seen["stored"].get(key, namespace) != namespace:
                continue
            if seen["live"].get(key, mid) == mid:
                out[mid] = SimpleNamespace(
                    org=org,
                    namespace=namespace,
                    memory_id=mid,
                    memory_key=key,
                    agent=EXTRACTOR_AGENT,
                    user_id="-",
                    session_id="-",
                    reach_removed=seen["removed"].get(key, ()),
                    label_set_id=0,
                    input_namespaces=(),
                    sensitivity="high" if key in seen["high"] else "",
                    expires_at=seen["high"].get(key) or seen["expires"].get(key),
                )
        return {mid: head for mid, head in out.items() if label_scope.admits(head, label)}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        unheld = {t: tuple(seen["unheld"]) for t in targets or ()}
        return label_scope.LabelScope(targets=targets, unheld=unheld)

    async def reviews(org: str, refs: list[tuple[str, str]]) -> dict:
        seen["reviewed"] = refs
        outcomes = {"m1": "correct", "m2": "wrong"}
        return {(ns, m): Review(outcomes.get(m, "pending")) for ns, m in refs}

    async def stored_report(org: str, namespace: str, task_id: str) -> None:
        return None

    monkeypatch.setattr(app.store, "items_page", items_page)
    monkeypatch.setattr(app.store, "progress", progress)
    monkeypatch.setattr(app.store, "stored_report", stored_report)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    monkeypatch.setattr(app.documents, "admitted_at", admitted_at)
    monkeypatch.setattr(app, "known_documents", known_documents)
    monkeypatch.setattr(decision_sample.records, "active_decision_records", active_decision_records)
    monkeypatch.setattr(decision_sample, "own_heads_by_ids", own_heads_by_ids)
    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(app.decision_sample, "reviews", reviews)
    return seen


async def test_get_reads_the_rule_and_each_origins_progress(task_store: dict[str, Any]) -> None:
    rule = _rule(origins=("meeting", "chat"), precision_per_origin=4, documents_per_origin=2)
    out = await app.get(_input(), _task_row(rule=rule))
    assert (out.task_id, out.state, out.rule_text) == ("t1", "open", ds.rule_text(rule))
    assert out.rule is not None and out.rule.precision_per_origin == 4
    assert out.drawn_at == datetime(2027, 4, 1, tzinfo=UTC)
    meeting, chat = out.origins["meeting"], out.origins["chat"]
    assert (meeting.precision_drawn, meeting.documents_drawn, meeting.linked_drawn) == (3, 3, 2)
    # One sampled decision confirmed, one marked wrong: a review stands on two.
    assert meeting.precision_reviewed == 2
    assert task_store["reviewed"] == [("policies", "m1"), ("policies", "m2"), ("policies", "m3")]
    assert (meeting.left, meeting.short) == (1, 1)
    assert (meeting.claimed, meeting.labelled_twice, meeting.adjudicated) == (2, 1, 1)
    assert (chat.precision_drawn, chat.short) == (0, 6)
    assert (chat.claimed, chat.labelled_twice, chat.adjudicated) == (0, 0, 0)
    assert out.items == [] and "page" not in task_store
    assert (out.figures, out.below_gate, out.reported_at) == ({}, [], None), "no report yet"


async def test_get_lists_the_items_the_callers_read_admits(task_store: dict[str, Any]) -> None:
    out = await app.get(_input(include_items=True, limit=1), _task_row())
    assert task_store["page"] == ("", 2)
    assert [(i.item_id, i.namespace, i.access, i.source_uri) for i in out.items] == [
        ("a1", "policies", "namespace", "doc://a"),
    ]
    assert out.next_cursor
    assert task_store["labelled"] == [[("policies", "doc://a")]]
    # The copy is checked at its exact address, and its proof is retained for the reply.
    assert task_store["known"] == [("policies", [("doc://p1", "policies-mirror/src")], True)]
    # The copy is named as the copy check reads it back: the copy the item stores.
    ((address, copy),) = task_store["known"][0][1]
    assert document_reads._copy_pair(address, copy) == ("policies-mirror", "doc://p1#src")

    last = await _read(_input(include_items=True, limit=1, cursor=out.next_cursor), _task_row())
    assert [(i.item_id, i.namespace, i.access, i.source_uri) for i in last.items] == [
        ("b2", "policies", "per_item", "doc://p1"),
    ]
    # The last page reads on past c3, whose copy the reader's list refuses, to the end.
    assert (last.next_cursor, task_store["page"]) == ("", ("c3", 4))


async def _read(input: DecisionSampleInput, row: dict[str, Any]) -> DecisionSampleOutput:
    """`get`'s answer to `input`, read on from its `cursor` as the handler opens it."""
    return await app.get(input, row, after=app.items_after(input, str(row["task_id"])))


def _paged(monkeypatch: pytest.MonkeyPatch, rows: Sequence[dict[str, Any]]) -> None:
    """The task's item rows are `rows`, read as `store.items_page` reads them: past item id
    `after`, in item id order, at most `limit`."""

    async def items_page(
        org: str, namespace: str, task_id: str, *, after: str, limit: int
    ) -> list[dict[str, Any]]:
        ordered = sorted(rows, key=lambda r: str(r["item_id"]))
        return [r for r in ordered if r["item_id"] > after][:limit]

    monkeypatch.setattr(app.store, "items_page", items_page)


async def test_a_page_reads_on_past_the_items_the_callers_read_does_not_admit(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page ends at an item the caller's read does not admit: its
    `next_cursor` would name that item's id, and the page would hold fewer items than
    `limit` while more the caller reads follow."""
    task_store["hidden"].add(("policies", "doc://b"))
    _paged(
        monkeypatch,
        [
            _item("a1", "doc://a"),
            _item("b2", "doc://b"),
            _item("c3", "doc://p2#src", per_item=1),
            _item("d4", "doc://d"),
            _item("e5", "doc://e"),
        ],
    )
    first = await app.get(_input(include_items=True, limit=2), _task_row())
    assert [i.item_id for i in first.items] == ["a1", "d4"]
    assert first.next_cursor not in ("", "b2", "c3")
    last = await _read(_input(include_items=True, limit=2, cursor=first.next_cursor), _task_row())
    assert ([i.item_id for i in last.items], last.next_cursor) == (["e5"], "")


async def test_no_page_is_empty_while_it_names_a_next_one(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page of items the caller's read admits none of answers a
    `next_cursor`: an empty page that says more follow tells of items the caller is not
    shown."""
    task_store["hidden"] |= {("policies", "doc://b"), ("policies", "doc://c")}
    _paged(monkeypatch, [_item("b2", "doc://b"), _item("c3", "doc://c"), _item("d4", "doc://d")])
    out = await app.get(_input(include_items=True, limit=1), _task_row())
    assert ([i.item_id for i in out.items], out.next_cursor) == (["d4"], "")


async def test_the_pages_are_the_same_whatever_items_they_leave_out(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an answer tells of the items the caller's read does not admit: a count
    of the page's items left out, or pages that end elsewhere, or more pages, beside
    them."""
    task_store["hidden"] |= {("policies", "doc://b"), ("policies", "doc://c")}
    shown = [_item("a1", "doc://a"), _item("d4", "doc://d"), _item("e5", "doc://e")]
    answers = []
    for rows in (shown, [*shown, _item("b2", "doc://b"), _item("c3", "doc://c")]):
        _paged(monkeypatch, rows)
        pages: list[dict[str, Any]] = []
        cursor = ""
        while True:
            out = await _read(_input(include_items=True, limit=1, cursor=cursor), _task_row())
            pages.append(out.model_dump(exclude={"next_cursor"}))
            if not (cursor := out.next_cursor):
                break
        answers.append(pages)
    assert answers[0] == answers[1]
    assert [[i["item_id"] for i in page["items"]] for page in answers[0]] == [
        ["a1"],
        ["d4"],
        ["e5"],
    ]


async def test_a_cursor_reads_on_only_the_list_it_was_answered_for(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page reads on from a cursor this build did not answer to the caller
    for the task: an item id written as one, a cursor of another task, or one answered to
    another admin. Each is refused 422 `CURSOR_INVALID`, and the client starts again."""
    _paged(monkeypatch, [_item("a1", "doc://a"), _item("d4", "doc://d")])

    def admin(subject: str) -> Any:
        return acting_as(principal("admin", subject=subject, namespaces=("policies",)))

    with admin("ana@example.com"):
        cursor = (await app.get(_input(include_items=True, limit=1), _task_row())).next_cursor
        assert cursor
        other_task = _task_row() | {"task_id": "t2"}
        for sent, row in (("a1", _task_row()), (cursor, other_task)):
            with pytest.raises(CursorInvalidError):
                await _read(_input(include_items=True, limit=1, cursor=sent), row)
        page = await _read(_input(include_items=True, limit=1, cursor=cursor), _task_row())
        assert ([i.item_id for i in page.items], page.next_cursor) == (["d4"], "")
    with admin("bo@example.com"), pytest.raises(CursorInvalidError):
        await _read(_input(include_items=True, limit=1, cursor=cursor), _task_row())


async def test_a_page_reads_on_from_no_cursor_of_a_claim_or_of_another_namespace(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page reads on from a cursor sealed for another list: a label claim's
    of the same task, whose place is in its labeller's hash order, or a page's of the
    task's id in another namespace. Each is refused 422 `CURSOR_INVALID`."""
    _paged(monkeypatch, [_item("a1", "doc://a"), _item("d4", "doc://d")])
    ana = "ana@example.com"
    label_op = "knowledge.suites.decision_label"
    claim = app.cursor_scope(label_op, "acme", "policies", "t1", "claim", "labelling", ana)
    elsewhere = app.cursor_scope(app.SAMPLE_OP, "acme", "drafts", "t1")
    with acting_as(principal("admin", subject=ana, namespaces=("policies", "drafts"))):
        for sent in (app.sealed_cursor(claim, [7, "a1"]), app.sealed_cursor(elsewhere, "a1")):
            with pytest.raises(CursorInvalidError):
                await _read(_input(include_items=True, limit=1, cursor=sent), _task_row())


async def test_a_page_holds_its_store_figures_back(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page of items answers its store figures: it reads on past the items
    the caller's read does not admit, so the figures would count them."""
    task_store["hidden"].add(("policies", "doc://b"))
    _paged(monkeypatch, [_item("a1", "doc://a"), _item("b2", "doc://b"), _item("d4", "doc://d")])
    read_page = app.store.items_page
    withheld: list[bool] = []

    async def items_page(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        withheld.append(request_work.store_parts_withheld())
        return await read_page(*args, **kwargs)

    monkeypatch.setattr(app.store, "items_page", items_page)
    with request_work.bind(request_work.RequestWork()):
        out = await app.get(_input(include_items=True, limit=1), _task_row())
    assert [i.item_id for i in out.items] == ["a1"]
    assert withheld and all(withheld)


def test_a_draw_takes_no_cursor() -> None:
    """Fails when a draw is sent with a cursor: no cursor is one of the task it draws, so
    its answer would refuse it only once the task is stored."""
    with pytest.raises(InputError, match="cursor"):
        _input("draw", include_items=True, cursor="a1")


async def test_an_item_whose_document_the_label_condition_leaves_out_is_hidden(
    task_store: dict[str, Any],
) -> None:
    """Fails when an item of the namespace is listed to a reader whose label condition
    leaves its document out: the reply would name a document that reader's list hides."""
    task_store["hidden"].add(("policies", "doc://a"))
    decision = _decision("d4", "decision:adopt")
    shown = await app.admitted("acme", "policies", [_item("a1", "doc://a"), decision])
    assert shown == set() and task_store["known"] == []


async def test_a_decision_whose_row_the_readers_label_leaves_out_is_hidden(
    task_store: dict[str, Any], item_lists: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a precision item is listed to a reader whose read admits its first
    document but whose label leaves out the sampled row, as a removal the row took from
    another document it was restated in does: the reply would name the id, key and
    lineage of a row `memory.get_by_id` answers as missing to that reader. Another
    writer's record of the key, unlabelled and readable, changes nothing."""
    page = [
        _decision("d1", "decision:adopt", "doc://a"),
        _decision("d2", "decision:held", "doc://b"),
        _decision("d3", "decision:held-copy", "doc://p1#src", per_item=1),
        _item("l4", "doc://c"),
    ]

    async def items_page(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return page

    monkeypatch.setattr(app.store, "items_page", items_page)
    task_store["writer"] |= {"decision:held": ("ada", "-", "-")}
    task_store["stored"] |= {
        "decision:adopt": "policies",
        "decision:held": "policies",
        "decision:held-copy": MIRROR,
    }
    task_store["removed"] |= {"decision:held": ("doc-b2",), "decision:held-copy": ("doc-b2",)}
    task_store["unheld"] = ("doc-b2",)
    out = await app.get(_input(include_items=True), _task_row())
    assert [i.item_id for i in out.items] == ["d1", "l4"]
    # One read of the page's sampled rows in the namespace and one in the mirror, where a
    # narrowing may have taken any of them, and none of a record; no document read for the
    # decisions the reader's read hides, nor a list asked for one.
    ids = ["id-decision:adopt", "id-decision:held", "id-decision:held-copy"]
    assert sorted(task_store["heads"]) == [("policies", ids), (MIRROR, ids)]
    assert "records" not in task_store and item_lists["records"] == []
    assert task_store["labelled"] == [[("policies", "doc://a"), ("policies", "doc://c")]]
    assert task_store["known"] == []


async def test_a_per_item_decision_is_listed_only_while_its_items_list_admits_the_reader(
    task_store: dict[str, Any], item_lists: dict[str, Any]
) -> None:
    """Fails when a sampled per-item decision is read in the namespace, where it is not
    stored, so it is never listed; when one is listed to a reader the current list of the
    item it governs from leaves out, though the copy it was first said in is admitted; or
    when one sampled in a mirror that is no longer the namespace's live one is read."""
    item_lists["governs"] = {"decision:open": "doc://p1#src", "decision:closed": "doc://p9#src"}
    item_lists["open"] = {"doc://p1#src"}
    task_store["stored"] |= {
        "decision:open": MIRROR,
        "decision:closed": MIRROR,
        "decision:old": "policies-retired",
    }
    old = _decision("d3", "decision:old", "doc://p1#src", per_item=1)
    page = [
        _decision("d1", "decision:open", "doc://p1#src", per_item=1),
        _decision("d2", "decision:closed", "doc://p1#src", per_item=1),
        old | {"item_namespace": "policies-retired"},
    ]
    assert await app.admitted("acme", "policies", page) == {"d1"}
    # Read by id in the namespace, which holds none of them, and in the live mirror alone,
    # whose decisions are admitted by each governing item's list.
    assert sorted(task_store["heads"]) == [
        ("policies", ["id-decision:closed", "id-decision:old", "id-decision:open"]),
        (MIRROR, ["id-decision:closed", "id-decision:open"]),
    ]
    assert item_lists["records"] == [(MIRROR, ["decision:closed", "decision:open"])]
    assert item_lists["prepared"] == [["policies"]]
    ((_, targets, _),) = task_store["known"]
    assert targets == [("doc://p1", f"{MIRROR}/src")]


# A key a narrowing leaves a decision of the namespace's own items at in the mirror: under
# a list origin's digest; the namespace key, as an earlier build's move kept it; or the
# namespace key with a scope's or a list origin's digest and an older build's digest after
# it, where that build copies a part.
_MIRROR_KEYS = {
    "under a list origin": lambda key: item_key("Policy", key, "drive/a"),
    "a plain key": lambda key: decision_key("Policy", key),
    "after a scope's key": lambda key: f"{decision_key('Policy', key)}~s0123abcd~{'e' * 16}",
    "after an item's key": lambda key: f"{item_key('Policy', key, 'drive/a')}~{'e' * 16}",
}


@pytest.mark.parametrize("shape", sorted(_MIRROR_KEYS))
async def test_a_decision_a_narrowing_took_into_the_mirror_is_listed_while_its_list_admits(
    task_store: dict[str, Any], item_lists: dict[str, Any], shape: str
) -> None:
    """A narrowing moves or copies a decision into the mirror with its edges, which keep
    naming the namespace's own documents, so a draw takes it from the mirror as an item of
    the namespace (`per_item` 0) for a caller the list of the item it governs from admits,
    whatever its key. Fails when its id is read in the namespace alone, where it is not
    stored, so the reader the draw counted it for never has it listed, the key shapes no
    per-item read derives among them; or when one is listed to a reader that list leaves
    out. A decision the namespace stores is listed by the namespace's read."""
    shaped = _MIRROR_KEYS[shape]
    opened, closed = shaped("Open?"), shaped("Shut?")
    item_lists["governs"] = {opened: "doc://p1#src", closed: "doc://p9#src"}
    item_lists["open"] = {"doc://p1#src"}
    task_store["stored"] |= {opened: MIRROR, closed: MIRROR, "decision:own": "policies"}
    page = [_decision("d1", opened), _decision("d2", closed), _decision("d3", "decision:own")]
    assert await app.admitted("acme", "policies", page) == {"d1", "d3"}
    ids = sorted([f"id-{opened}", f"id-{closed}", "id-decision:own"])
    assert sorted(task_store["heads"]) == [("policies", ids), (MIRROR, ids)]
    assert item_lists["records"] == [(MIRROR, sorted([opened, closed]))]
    # Listed by the namespace's own document it was first said in, which the reader's
    # label admits; no copy is asked for it.
    assert task_store["labelled"] == [[("policies", "doc://a")]]
    assert task_store["known"] == []


async def test_a_per_item_decision_is_hidden_while_no_admission_can_be_decided(
    task_store: dict[str, Any], item_lists: dict[str, Any]
) -> None:
    """Fails when a sampled per-item decision is listed while the per-item read plan
    failed, which decides no admission: the reply would name a decision of an item the
    reader's list may leave out."""
    item_lists["governs"] = {"decision:open": "doc://p1#src"}
    item_lists["open"] = {"doc://p1#src"}
    item_lists["unread"] = True
    task_store["stored"] |= {"decision:open": MIRROR}
    page = [_decision("d1", "decision:open", "doc://p1#src", per_item=1)]
    assert await app.admitted("acme", "policies", page) == set()
    # Its id is looked for in the namespace alone: the mirror's rows are not read.
    assert task_store["heads"] == [("policies", ["id-decision:open"])]
    assert item_lists["records"] == []


async def test_a_decision_moved_from_the_mirror_is_read_and_reviewed_in_the_namespace(
    task_store: dict[str, Any], item_lists: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a sampled decision is read by id or reviewed where the document it was
    first said in is rather than where it is stored: one moved from the mirror into the
    namespace, its id, key and edges kept, would never have its review counted, and one
    the mirror stores would be reviewed in the namespace. Fails too when the moved one's
    item is listed: it names the per-item copy the decision was first said in, which no
    reader is admitted to once its source is collection-wide."""
    task_store["stored"] |= {"decision:moved": "policies", "decision:held": MIRROR}
    item_lists["governs"] = {"decision:held": "doc://p1#src"}
    item_lists["open"] = {"doc://p1#src"}
    moved = _decision("d1", "decision:moved", "doc://retired#src", per_item=1)
    held = _decision("d2", "decision:held", "doc://p1#src", per_item=1)
    assert await app.admitted("acme", "policies", [moved, held]) == {"d2"}
    # The moved one is served in the namespace, with no list asked, and hidden by its
    # retired copy alone; the mirror's is served by its list.
    assert item_lists["records"] == [(MIRROR, ["decision:held"])]
    ((_, asked, _),) = task_store["known"]
    assert sorted(uri for uri, _ in asked) == ["doc://p1", "doc://retired"]
    asked: list[list[tuple[str, str]]] = []

    async def reviews(org: str, refs: list[tuple[str, str]]) -> dict:
        asked.append(list(refs))
        stands = {
            ("policies", "id-decision:moved"): "correct",
            (MIRROR, "id-decision:held"): "wrong",
        }
        return {ref: Review(stands.get(ref, "pending")) for ref in refs}

    async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
        return [{"row_kind": "item", **r} for r in (moved, held)]

    monkeypatch.setattr(app.decision_sample, "reviews", reviews)
    monkeypatch.setattr(app.store, "progress", progress)
    out = await app.get(_input(), _task_row(rule=_rule(origins=("meeting",))))
    assert out.origins["meeting"].precision_reviewed == 2
    # Each in the namespace; in the mirror, only the one the mirror stores and whose
    # item's list admits the caller.
    assert asked == [
        [("policies", "id-decision:moved"), ("policies", "id-decision:held")],
        [(MIRROR, "id-decision:held")],
    ]


async def test_a_decision_is_listed_only_while_its_sampled_row_is_live(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a precision item is listed while the extractor's live row at its key is
    not the sampled decision: after a purge of the sampled decision, under another
    writer's record of the key, the reply would name the purged decision's id; after the
    extractor held the key under a new id, it would name an id no live row holds, whose
    review never counts for the item. Fails too when an item is hidden while its sampled
    decision is live and the key's active record is another writer's, as a later record
    of the key makes it."""
    ada = ("ada", "-", "-")
    page = [
        _decision("d1", "decision:adopt"),
        _decision("d2", "decision:purged"),
        _decision("d3", "decision:renewed"),
        _decision("d4", "decision:restated"),
        _item("l5", "doc://c"),
    ]

    async def items_page(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return page

    monkeypatch.setattr(app.store, "items_page", items_page)
    keys = ["decision:adopt", "decision:purged", "decision:renewed", "decision:restated"]
    task_store["writer"] |= {"decision:purged": ada, "decision:restated": ada}
    task_store["live"] |= {"decision:purged": None, "decision:renewed": "id-new"}
    task_store["stored"] |= dict.fromkeys(keys, "policies")
    out = await app.get(_input(include_items=True), _task_row())
    assert [i.item_id for i in out.items] == ["d1", "d4", "l5"]
    # One read of the page's sampled rows by id, in the namespace and in the mirror.
    ids = [f"id-{k}" for k in keys]
    assert task_store["heads"] == [("policies", ids), (MIRROR, ids)]
    assert task_store["labelled"] == [[("policies", "doc://a"), ("policies", "doc://c")]]


@pytest.mark.parametrize("timer", ["high", "expires"], ids=["high", "no-level"])
async def test_a_decision_whose_row_is_past_its_expiry_is_hidden(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch, timer: str
) -> None:
    """Fails when a precision item is listed while its sampled decision is a row past
    its expiry, `high` or of no level, which `memory.get_by_id` does not serve: the reply
    would name a decision no read by id returns. Fails too when a row whose expiry is
    ahead is hidden."""
    page = [
        _decision("d1", "decision:lapsed"),
        _decision("d2", "decision:held"),
        _item("l3", "doc://c"),
    ]

    async def items_page(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return page

    monkeypatch.setattr(app.store, "items_page", items_page)
    now = datetime.now(UTC).replace(tzinfo=None)
    task_store[timer] |= {
        "decision:lapsed": now - timedelta(minutes=1),
        "decision:held": now + timedelta(days=1),
    }
    task_store["stored"] |= {"decision:lapsed": "policies", "decision:held": "policies"}
    out = await app.get(_input(include_items=True), _task_row())
    assert [i.item_id for i in out.items] == ["d2", "l3"]
    ids = ["id-decision:held", "id-decision:lapsed"]
    assert task_store["heads"] == [("policies", ids), (MIRROR, ids)]


# A copy address of an assigned source whose connection nobody verified within the bound.
SOURCE_ID = "0f8e3c1a-1111-4222-8333-944455556666"
WITHHELD_COPY = f"source-doc:{SOURCE_ID}/notes/standup"


@pytest.fixture
def unverified(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Reads of the namespace withhold the copies of `SOURCE_ID`; the namespaces of every
    stamp read."""
    asked: list[list[str]] = []

    async def withheld(org: str, namespaces: Sequence[str], **_: Any) -> Withheld:
        asked.append(list(namespaces))
        return Withheld(pairs=frozenset({("policies", SOURCE_ID)}))

    monkeypatch.setattr(app.copy_freshness, "withheld", withheld)
    return asked


async def test_an_item_whose_copy_a_read_withholds_is_hidden(
    task_store: dict[str, Any], unverified: list[list[str]]
) -> None:
    """Fails when an item of the namespace is listed while a read of the namespace
    withholds its copy: the reply would name a copy whose source went unverified."""
    items = [_item("a1", "doc://a"), _item("w2", WITHHELD_COPY)]
    assert await app.admitted("acme", "policies", items) == {"a1"}
    assert task_store["labelled"] == [[("policies", "doc://a")]]
    assert unverified == [["policies"]]


async def test_progress_reads_a_withheld_copy_as_left(
    task_store: dict[str, Any], unverified: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the heads a task's progress reads take a copy a read withholds as live."""
    reads: list[list[str]] = []

    async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
        items = (_item("a1", "doc://a"), _item("a2", WITHHELD_COPY))
        return [{"row_kind": "item", **r, "origin": "chat"} for r in items]

    async def revision_heads(org: str, namespace: str, part: list[str]) -> dict:
        reads.append(part)
        return {u: RevisionHead(1, 1, 10) for u in part}

    monkeypatch.setattr(app.store, "progress", progress)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    out = await app.get(_input(), _task_row(rule=_rule(origins=("chat",))))
    assert out.origins["chat"].left == 1
    assert reads == [["doc://a"]]


async def test_a_per_item_address_that_prefixes_many_others_is_checked_exactly(
    task_store: dict[str, Any],
) -> None:
    """Fails when a per-item item is admitted only if its address is found among the
    rows a prefix match lists: one whose address prefixes hundreds of others falls off
    such a page and reads as hidden to a reader its access list admits."""
    items = [_item(f"i{n:04}", f"doc://issues/{n}#src", per_item=1) for n in range(1, 1001)]
    shown = await app.admitted("acme", "policies", items)
    assert shown == {r["item_id"] for r in items}
    ((namespace, targets, publish),) = task_store["known"]
    assert (namespace, publish, len(targets)) == ("policies", True, 1000)
    assert ("doc://issues/1", "policies-mirror/src") in targets


async def test_progress_reads_heads_a_form_field_of_addresses_at_a_time(
    task_store: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the live heads of a task's items are read in one bound list longer than
    ClickHouse takes in one field, or an item is left out of every read."""
    uris = [f"https://wiki.example.com/{'section/' * 6}page-{n:05}" for n in range(3000)]
    reads: list[list[str]] = []

    async def progress(org: str, namespace: str, task_id: str) -> list[dict[str, Any]]:
        items = (_item(f"i{n:05}", uri) for n, uri in enumerate(uris))
        return [{"row_kind": "item", **r, "origin": "document"} for r in items]

    async def revision_heads(org: str, namespace: str, part: list[str]) -> dict:
        reads.append(part)
        return {u: RevisionHead(1, 1, 10) for u in part[1:]}

    monkeypatch.setattr(app.store, "progress", progress)
    monkeypatch.setattr(app.documents, "revision_heads", revision_heads)
    out = await app.get(_input(), _task_row(rule=_rule(origins=("document",))))
    assert len(reads) > 1
    widths = [sum(app.ch_params.rendered_width(u) for u in part) for part in reads]
    assert max(widths) <= app.ch_params.FIELD_BYTES
    assert sorted(u for p in reads for u in p) == sorted(uris)
    assert out.origins["document"].left == len(reads)


@pytest.mark.parametrize("read", ["items_page", "progress"])
async def test_a_task_read_a_draw_answers_by_sees_its_own_insert(
    read: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the item page or the progress a draw answers with right after its insert
    is read without sequential consistency: a replica that has not the insert yet answers
    nothing drawn."""
    sequential: list[bool] = []

    class Client:
        async def query_all(self, sql: str, params: Any, **_: Any) -> list[dict[str, Any]]:
            sequential.append(sequential_reads_active())
            return []

    monkeypatch.setattr(app.store.ch, "get_client", Client)
    paged = {"after": "", "limit": 10} if read == "items_page" else {}
    assert await getattr(app.store, read)("acme", "policies", "t1", **paged) == []
    assert sequential == [True]


# --- erasure --------------------------------------------------------------------------------


def test_the_census_counts_the_table_for_both_scopes() -> None:
    (substrate,) = [s for s in census._CENSUS if s.table == TABLE]
    assert (substrate.ns_step, substrate.user_step) == (
        "decision_strata.delete",
        "decision_strata.delete",
    )
    assert substrate.ns_pred == predicates.STRATA_NS_EQ
    assert substrate.user_pred == predicates.STRATA_PERSON_UP_TO
    assert substrate.sequential
    assert TABLE in mutations.LIGHTWEIGHT_PURGE_TABLES
