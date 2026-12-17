"""Removal requests: filing one as a viewer (the target read as the caller reads it, the id
a link and its address share, a declined one asked again), resolving one with
`resolution_action` through `knowledge.reports.update`, and a speaker erasure that takes
one and resolves it when it finishes.

These tests fail when a removal request is filed before every replica stores its columns,
when an item the caller cannot read is told apart from an absent one, when the note is
hashed into the id, when a request resolves while what was done has not finished, when a
speaker erasure the caller may not name is told apart from an unknown one, and when a
failed erasure registration leaves a request taken by it."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import ch
from server.core.errors import NotFoundError, OverloadedError, ValidationError
from server.erasure.app import handlers as erasure_handlers
from server.erasure.app import hold_waits, speaker_saga
from server.erasure.store import hold_waits as hold_waits_store
from server.erasure.store import ledger as erasure_ledger
from server.knowledge.api.models_reports import (
    KnowledgeReportsRequestRemovalInput,
    KnowledgeReportsUpdateInput,
)
from server.knowledge.app import document_removals, document_state, record_writes
from server.knowledge.app import removal_requests as app
from server.knowledge.app import reports as reports_app
from server.knowledge.domain import reports as rules
from server.knowledge.domain.removals import Removal
from server.knowledge.store import reports as reports_store

ORG, NS = "acme", "team"
ADDRESS = "zoom://acme/weekly-2026-11-03"
LINK = "https://acme.slack.com/archives/C0123ABCD/p1700000000123456"
THREAD = "slack://T1/C0123ABCD/1700000000.123456"
ERASURE = "3f1c2f0e-7b0a-4c59-9d0e-2a4c8f1e5b77"
OTHER_ERASURE = "9a9a2f0e-7b0a-4c59-9d0e-2a4c8f1e5b77"
ANA, OLGA, BOB = "ana@acme.com", "olga@acme.com", "bob@acme.com"
# The reads the `world` fixture answers, as the server makes them.
STATUS_AS_CALLER = erasure_handlers.speaker_status_as_caller
ERASURES_WAITING = hold_waits.erasures_waiting
COMPLETED_AMONG = erasure_ledger.completed_among


class _World:
    """The report store as its latest versions, and what the request reads: documents by
    address, links to addresses, memory rows by id, speaker erasures, removal records, and
    document heads."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.inserts: list[dict[str, Any]] = []
        self.reads = 0
        self.person = ANA
        self.held = True
        self.addresses: dict[str, str] = {ADDRESS: ADDRESS, THREAD: THREAD, LINK: THREAD}
        self.documents: dict[str, dict[str, Any]] = {
            ADDRESS: {"ingested_format": "transcript"},
            THREAD: {"source_kind": "slack"},
            "docs/handbook.md": {},
        }
        self.memories: dict[str, SimpleNamespace] = {}
        self.erasures: dict[str, SimpleNamespace] = {}
        self.waiting: set[str] = set()
        self.records: dict[str, Removal] = {}
        self.heads: dict[str, bool] = {}
        self.cited: dict[str, str] = {}
        self.copies_asked: list[Any] = []

    # reports_store
    async def latest(self, org: str, namespace: str, report_id: str, **_: Any) -> Any:
        self.reads += 1
        row = self.rows.get(report_id)
        return dict(row) if row and row["namespace"] == namespace else None

    async def latest_in(self, org: str, namespaces: list[str], report_id: str) -> Any:
        row = self.rows.get(report_id)
        return dict(row) if row and row["namespace"] in namespaces else None

    async def insert_version(self, row: dict[str, Any], **_: Any) -> None:
        self.inserts.append(dict(row))
        self.rows[row["report_id"]] = dict(row)

    async def taken_by_erasure(self, org: str, erasure_id: str) -> list[tuple[str, str]]:
        self.reads += 1
        return [
            (r["namespace"], r["report_id"])
            for r in self.rows.values()
            if r["kind"] == "remove"
            and r["state"] == "taken"
            and json.loads(r["resolution_action"] or "{}").get("ref") == erasure_id
        ]

    async def taken_by_document(self, org: str, namespace: str, addresses: list[str]) -> list[str]:
        self.reads += 1
        out = []
        for r in self.rows.values():
            action = json.loads(r["resolution_action"] or "{}")
            if (
                r["kind"] == "remove"
                and r["state"] == "taken"
                and action.get("kind") in ("rule_added", "deleted_for_good")
                and action.get("address") in addresses
            ):
                out.append(r["report_id"])
        return out

    def report(self, report_id: str = "rep-1", **over: Any) -> dict[str, Any]:
        """A removal request about the transcript, filed by Ana, stored."""
        row = {
            **reports_app.blank_version(ORG, NS, ANA),
            "report_id": report_id,
            "version": 3,
            "kind": "remove",
            "remove_what": "item",
            "target_kind": "document",
            "target_key": ADDRESS,
            **over,
        }
        self.rows[report_id] = row
        return row

    def erasure(self, erasure_id: str, status: str, namespaces: list[str], org: str = ORG) -> None:
        scope = json.dumps({"namespaces": namespaces, "emails": 1})
        self.erasures[erasure_id] = SimpleNamespace(org=org, scope_value=scope, status=status)


def _record(state: str, kind: str = "privacy", uri: str = ADDRESS) -> Removal:
    return Removal(
        removal_id="rm-1",
        kind=kind,
        cause="rule",
        state=state,
        source_name="board-calls",
        item_type="meeting_transcript",
        item_time=None,
        hold_ids=(),
        pass_id="",
        source_uri=uri,
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()
    for name in ("latest", "latest_in", "insert_version", "taken_by_erasure", "taken_by_document"):
        monkeypatch.setattr(reports_store, name, getattr(w, name))
    monkeypatch.setattr(reports_app, "require_fleet", AsyncMock())
    monkeypatch.setattr(reports_app, "every_replica_stores_reports", AsyncMock(return_value=True))

    async def person(org: str) -> str:
        return w.person

    monkeypatch.setattr(record_writes, "person", person)

    @asynccontextmanager
    async def claim(name: str) -> AsyncIterator[bool]:
        yield w.held

    monkeypatch.setattr(record_writes, "claim", claim)

    async def fenced(row: dict[str, Any], started_s: int, people: set[str], **kw: Any) -> None:
        await kw["insert"](row)

    monkeypatch.setattr(record_writes, "fenced_insert", fenced)

    from server.knowledge.app import document_reads, sources

    async def address_of(org: str, namespace: str, value: str) -> str | None:
        return w.addresses.get(value)

    monkeypatch.setattr(sources, "document_address", address_of)

    async def copy(org: str, namespace: str, address: str, owner: Any, **_: Any) -> Any:
        w.copies_asked.append(owner)
        meta = w.documents.get(address)
        if meta is None:
            return None
        doc = SimpleNamespace(metadata=json.dumps(meta), revision=2, content_sha256="c" * 64)
        return doc, "copy-1"

    monkeypatch.setattr(document_reads, "document_copy", copy)

    from server.memory.app import handlers as memory_handlers

    async def by_id(input: Any) -> Any:
        return w.memories.get(input.memory_id, SimpleNamespace(found=False, namespace=None))

    monkeypatch.setattr(memory_handlers, "handle_memory_get_by_id", by_id)

    async def status(erasure_id: str) -> Any:
        return w.erasures.get(erasure_id)

    monkeypatch.setattr(erasure_handlers, "speaker_status_as_caller", status)

    async def waiting(org: str, ids: list[str]) -> set[str]:
        return w.waiting & set(ids)

    monkeypatch.setattr(app.hold_waits, "erasures_waiting", waiting)

    async def completed(org: str, ids: list[str]) -> set[str]:
        return {i for i in ids if i in w.erasures and w.erasures[i].status == "completed"}

    monkeypatch.setattr(erasure_ledger, "completed_among", completed)

    async def removal_of(org: str, namespace: str, address: str) -> Removal | None:
        return w.records.get(address)

    monkeypatch.setattr(document_removals, "removal_of", removal_of)

    async def heads(org: str, namespace: str, keys: Any) -> dict[str, Any]:
        return {k: SimpleNamespace(deleted=w.heads[k]) for k in keys if k in w.heads}

    monkeypatch.setattr(document_state, "head_facts", heads)

    from server.memory.app import speaker_decisions

    async def cited(org: str, keys: list[Any]) -> dict[Any, str]:
        return {k: w.cited[k[-1]] for k in keys if k[-1] in w.cited}

    monkeypatch.setattr(speaker_decisions, "cited_documents", cited)
    return w


def _ask(**over: Any) -> Any:
    body: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "target": {"source_uri": ADDRESS},
        "remove_what": "my_words",
        **over,
    }
    return app.handle_knowledge_reports_request_removal(KnowledgeReportsRequestRemovalInput(**body))


def _update(report_id: str = "rep-1", **over: Any) -> Any:
    body = {"org": ORG, "namespace": NS, "report_id": report_id, **over}
    return reports_app.handle_knowledge_reports_update(KnowledgeReportsUpdateInput(**body))


def _refused(e: pytest.ExceptionInfo[Any]) -> str:
    return str(e.value.extra.get("reason"))


# ---- filing --------------------------------------------------------------------------


async def test_a_request_waits_for_every_replica_to_store_its_columns(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = AsyncMock(side_effect=OverloadedError("not yet", retry_after_s=30))
    monkeypatch.setattr(reports_app, "require_fleet", gate)
    with pytest.raises(OverloadedError):
        await _ask()
    gate.assert_awaited_once_with(rules.REMOVAL_REQUEST_MIGRATION)
    assert world.inserts == []


async def test_a_viewer_files_a_request_about_a_readable_transcript(world: _World) -> None:
    out = await _ask()
    assert out.state == "open"
    [row] = world.inserts
    assert row["report_id"] == out.report_id
    assert (row["kind"], row["state"], row["remove_what"]) == ("remove", "open", "my_words")
    assert (row["target_kind"], row["target_key"], row["target_copy"]) == (
        "document",
        ADDRESS,
        "copy-1",
    )
    assert (row["reporter"], row["problem"], row["resolution_action"]) == (ANA, "", "")


async def test_an_unreadable_or_unknown_item_is_one_not_found(world: _World) -> None:
    # A link the server resolves to nothing, an address with no copy the caller reads.
    for target in ("https://acme.slack.com/archives/C9/p1", "zoom://acme/someone-elses"):
        with pytest.raises(NotFoundError, match="was not found"):
            await _ask(target={"source_uri": target})
    world.addresses["zoom://acme/hidden"] = "zoom://acme/hidden"
    with pytest.raises(NotFoundError, match="was not found"):
        await _ask(target={"source_uri": "zoom://acme/hidden"})
    assert world.inserts == []


async def test_a_document_is_read_in_the_namespaces_own_copy(world: _World) -> None:
    """Fails when a request reads a mirrored copy: no admin of the namespace removes one,
    and every document action on the request reads the namespace's own copy."""
    await _ask()
    assert world.copies_asked == [""]


async def test_a_document_that_is_no_discussion_is_refused(world: _World) -> None:
    world.addresses["docs/handbook.md"] = "docs/handbook.md"
    with pytest.raises(ValidationError) as refused:
        await _ask(target={"source_uri": "docs/handbook.md"})
    assert _refused(refused) == "not_discussion"


async def test_a_thread_asked_by_its_link_and_by_its_address_is_one_request(
    world: _World,
) -> None:
    by_link = await _ask(target={"source_uri": LINK})
    assert world.inserts[0]["target_key"] == THREAD
    by_address = await _ask(target={"source_uri": THREAD})
    assert by_address.report_id == by_link.report_id
    assert len(world.inserts) == 1


async def test_a_decision_is_asked_by_its_id_in_its_own_namespace(world: _World) -> None:
    def decision(**over: Any) -> SimpleNamespace:
        fields = {
            "found": True,
            "namespace": NS,
            "memory_type": "decision",
            "origin": "meeting",
            "agent": "support",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "decisions/pricing",
            "version": 7,
            "content_sha256": "d" * 64,
        }
        return SimpleNamespace(**{**fields, **over})

    world.memories = {
        "m-1": decision(),
        "m-elsewhere": decision(namespace="other"),
        "m-note": decision(memory_type="fact"),
        "m-doc": decision(origin="document"),
    }
    out = await _ask(target={"memory_id": "m-1"}, remove_what="item")
    row = world.rows[out.report_id]
    assert (row["target_kind"], row["target_key"], row["agent"]) == (
        "memory",
        "decisions/pricing",
        "support",
    )
    with pytest.raises(NotFoundError):
        await _ask(target={"memory_id": "m-elsewhere"})
    for memory_id in ("m-note", "m-doc"):
        with pytest.raises(ValidationError) as refused:
            await _ask(target={"memory_id": memory_id})
        assert _refused(refused) == "not_discussion"


async def test_asking_again_with_another_note_answers_the_same_request(world: _World) -> None:
    first = await _ask(note="Please.")
    again = await _ask(note="Please, the merger part.")
    assert again.report_id == first.report_id and len(world.inserts) == 1
    assert world.rows[first.report_id]["problem"] == "Please."
    # Asking for something else is another request.
    other = await _ask(remove_what="item")
    assert other.report_id != first.report_id


async def test_a_declined_request_asked_again_opens_with_the_new_note(world: _World) -> None:
    first = await _ask(note="Please.")
    declined = rules.resolution_action_text("declined", "", "kept for the audit")
    world.rows[first.report_id] |= {
        "state": "dismissed",
        "resolution_action": declined,
        "reason": "kept for the audit",
        "reason_by": OLGA,
        "assignee": OLGA,
    }
    again = await _ask(note="It names my health.")
    assert (again.report_id, again.state) == (first.report_id, "open")
    row = world.rows[first.report_id]
    assert (row["version"], row["state"], row["assignee"]) == (2, "open", "")
    assert (row["resolution_action"], row["reason"], row["problem"]) == (
        "",
        "",
        "It names my health.",
    )


async def test_a_resolved_request_asked_again_is_answered_as_it_is(world: _World) -> None:
    first = await _ask()
    world.rows[first.report_id]["state"] = "resolved"
    count = len(world.inserts)
    again = await _ask()
    assert (again.report_id, again.state) == (first.report_id, "resolved")
    assert len(world.inserts) == count


# ---- resolving with knowledge.reports.update -----------------------------------------


async def test_resolve_without_an_action_or_with_a_revision_is_refused(world: _World) -> None:
    world.report()
    with pytest.raises(ValidationError) as refused:
        await _update(action="resolve")
    assert _refused(refused) == "resolution_action_missing"
    with pytest.raises(ValidationError) as refused:
        await _update(action="dismiss", reason="no")
    assert _refused(refused) == "resolution_action_missing"
    with pytest.raises(ValidationError) as refused:
        await _update(
            action="resolve",
            resolution_revision="3",
            resolution_action={"kind": "excluded"},
        )
    assert _refused(refused) == "reference_misplaced"
    assert world.inserts == []


async def test_an_action_without_an_action_is_refused_before_the_report_is_read(
    world: _World,
) -> None:
    world.report()
    with pytest.raises(ValidationError) as refused:
        await _update(resolution_action={"kind": "excluded"}, related=["rep-2"])
    assert _refused(refused) == "resolution_action_needs_action"
    assert (world.reads, world.inserts) == (0, [])


async def test_an_action_on_another_kind_of_report_is_refused(world: _World) -> None:
    world.report(kind="incorrect")
    with pytest.raises(ValidationError) as refused:
        await _update(action="resolve", resolution_action={"kind": "excluded"})
    assert _refused(refused) == "not_a_removal_request"


async def test_decline_dismisses_with_the_reason_the_requester_reads(world: _World) -> None:
    world.report()
    out = await _update(
        action="dismiss",
        expected_version=3,
        resolution_action={"kind": "declined", "reason": "kept for the audit"},
    )
    assert out.state == "dismissed"
    row = world.rows["rep-1"]
    assert (row["reason"], row["reason_by"]) == ("kept for the audit", ANA)
    assert json.loads(row["resolution_action"]) == {
        "kind": "declined",
        "ref": "",
        "reason": "kept for the audit",
    }


async def test_excluded_resolves_once_the_head_is_gone_and_keeps_the_address(
    world: _World,
) -> None:
    world.report()
    world.heads[ADDRESS] = False
    with pytest.raises(ValidationError) as refused:
        await _update(action="resolve", resolution_action={"kind": "excluded"})
    assert _refused(refused) == "removal_not_recorded" and world.inserts == []
    world.heads[ADDRESS] = True
    out = await _update(action="resolve", resolution_action={"kind": "excluded"})
    assert out.state == "resolved"
    stored = json.loads(world.rows["rep-1"]["resolution_action"])
    assert stored == {"kind": "excluded", "ref": "", "reason": "", "address": ADDRESS}
    # Reads serve no address.
    served = reports_app.served_action(world.rows["rep-1"]["resolution_action"])
    assert served is not None and "address" not in served.model_dump()


async def test_reopen_clears_the_action(world: _World) -> None:
    action = rules.resolution_action_text("excluded", "", "", ADDRESS)
    world.report(state="resolved", resolution_action=action, assignee=OLGA)
    out = await _update(action="reopen", reason="The copy came back.")
    assert out.state == "open"
    assert (world.rows["rep-1"]["resolution_action"], world.rows["rep-1"]["assignee"]) == ("", "")


async def test_a_completed_speaker_erasure_resolves_and_replaces_the_note(world: _World) -> None:
    world.report(remove_what="my_words", problem="I said my salary.")
    world.erasure(ERASURE, "completed", [NS])
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert out.state == "resolved"
    assert world.rows["rep-1"]["problem"] == rules.NOTE_REMOVED


async def test_a_running_erasure_takes_the_request_until_after_saga(
    world: _World,
) -> None:
    world.report(remove_what="my_words", problem="I said my salary.")
    world.erasure(ERASURE, "in_progress", [NS])
    world.person = OLGA
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert out.state == "taken"
    assert (world.rows["rep-1"]["assignee"], world.rows["rep-1"]["problem"]) == (
        OLGA,
        "I said my salary.",
    )
    world.erasures[ERASURE].status = "completed"
    assert await app.finish_by_erasure(ORG, ERASURE) == 1
    row = world.rows["rep-1"]
    assert (row["state"], row["problem"], row["reporter"]) == (
        "resolved",
        rules.NOTE_REMOVED,
        ANA,
    )


async def test_a_completed_erasure_with_waits_stays_taken_until_they_are_done(
    world: _World,
) -> None:
    world.report(remove_what="my_words")
    world.erasure(ERASURE, "completed", [NS])
    world.waiting = {ERASURE}
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert out.state == "taken"
    world.waiting = set()
    await speaker_saga.after_waits_done(ORG, [ERASURE])
    assert world.rows["rep-1"]["state"] == "resolved"


async def test_a_release_during_a_running_saga_leaves_the_request_to_the_saga(
    world: _World,
) -> None:
    """Fails when a release that frees the last wait of a saga still running its later
    steps finishes the request: the requester would read that their words were removed
    before the saga finished, and keep reading it if the saga then failed."""
    action = rules.resolution_action_text("speaker_erasure", ERASURE, "")
    world.report(remove_what="my_words", state="taken", assignee=OLGA, resolution_action=action)
    world.erasure(ERASURE, "in_progress", [NS])
    await speaker_saga.after_waits_done(ORG, [ERASURE])
    assert world.rows["rep-1"]["state"] == "taken" and world.inserts == []
    world.erasures[ERASURE].status = "completed"
    await speaker_saga.after_saga(ORG, ERASURE)
    assert world.rows["rep-1"]["state"] == "resolved"


async def test_the_reads_that_finish_a_speaker_request_are_sequential(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a finisher decides on the erasure's status, its waits or its completion
    read without sequential consistency: a replica that has not seen the saga complete,
    or its last wait done, leaves the request taken for good."""
    monkeypatch.setattr(erasure_handlers, "speaker_status_as_caller", STATUS_AS_CALLER)
    monkeypatch.setattr(hold_waits, "erasures_waiting", ERASURES_WAITING)
    monkeypatch.setattr(erasure_ledger, "completed_among", COMPLETED_AMONG)
    reads: list[tuple[str, bool]] = []

    async def status(input: Any) -> Any:
        reads.append(("status", ch.sequential_reads_active()))
        scope = json.dumps({"namespaces": [NS]})
        return SimpleNamespace(
            found=True, scope_type="speaker", org=ORG, scope_value=scope, status="completed"
        )

    async def hold_counts(org: str, ids: Any, **_: Any) -> list[dict[str, Any]]:
        reads.append(("waits", ch.sequential_reads_active()))
        return []

    class _Ledger:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> Any:
            reads.append(("completed", ch.sequential_reads_active()))
            return [{"erasure_id": i} for i in params["ids"]]

    monkeypatch.setattr(erasure_handlers, "handle_erasure_status", status)
    monkeypatch.setattr(hold_waits_store, "hold_counts", hold_counts)
    monkeypatch.setattr(erasure_ledger, "_default_client", _Ledger)
    action = rules.resolution_action_text("speaker_erasure", ERASURE, "")
    world.report(state="taken", assignee=OLGA, resolution_action=action)
    assert await app.settle_taken(ORG, NS, "rep-1", "speaker_erasure", ERASURE) is not None
    for finisher in (
        speaker_saga.after_saga(ORG, ERASURE),
        speaker_saga.after_waits_done(ORG, [ERASURE]),
    ):
        world.report(state="taken", assignee=OLGA, resolution_action=action)
        await finisher
        assert world.rows["rep-1"]["state"] == "resolved"
    assert [name for name, _ in reads] == ["status", "waits", "waits", "waits", "completed"]
    assert all(sequential for _, sequential in reads), reads


async def test_a_settle_that_fails_answers_the_taken_version(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an error of the read after the write fails an update whose taken version
    is stored: a client that retries would meet a conflict for a write that landed."""
    world.report(remove_what="my_words")
    world.erasure(ERASURE, "in_progress", [NS])
    monkeypatch.setattr(app, "settle_taken", AsyncMock(side_effect=RuntimeError("replica down")))
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert (out.state, out.version) == ("taken", 4)
    assert world.rows["rep-1"]["state"] == "taken"


async def test_an_erasure_that_completes_between_the_read_and_the_write_is_settled(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.report(remove_what="my_words")
    world.erasure(ERASURE, "in_progress", [NS])
    real = app.erasure_for_report
    calls: list[str] = []

    async def first_running(org: str, namespace: str, erasure_id: str) -> Any:
        calls.append(erasure_id)
        if len(calls) == 2:  # the saga completed after the update read it
            world.erasures[ERASURE].status = "completed"
        return await real(org, namespace, erasure_id)

    monkeypatch.setattr(app, "erasure_for_report", first_running)
    out = await _update(
        action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
    )
    assert out.state == "resolved" and len(calls) == 2


@pytest.mark.parametrize(
    "case", ["unknown", "other org", "user scope", "other namespace", "not readable"]
)
async def test_an_erasure_the_caller_may_not_name_is_one_refusal(world: _World, case: str) -> None:
    world.report(remove_what="my_words")
    if case == "other org":
        world.erasure(ERASURE, "completed", [NS], org="other")
    elif case == "other namespace":
        world.erasure(ERASURE, "completed", ["elsewhere"])
    # "unknown", "user scope" and "not readable" all read as None as the caller: the
    # status read answers no speaker saga it may read.
    with pytest.raises(ValidationError) as refused:
        await _update(
            action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
        )
    assert _refused(refused) == "speaker_erasure_unknown"
    assert "no speaker erasure with this id covers this namespace" in str(refused.value)
    assert world.inserts == []


async def test_a_failed_erasure_is_refused(world: _World) -> None:
    world.report(remove_what="my_words")
    world.erasure(ERASURE, "failed", [NS])
    with pytest.raises(ValidationError) as refused:
        await _update(
            action="resolve", resolution_action={"kind": "speaker_erasure", "ref": ERASURE}
        )
    assert _refused(refused) == "speaker_erasure_failed"


# ---- a speaker erasure that takes the request ----------------------------------------


@pytest.mark.parametrize("state", ["resolved", "dismissed"])
async def test_an_erasure_takes_no_closed_request(world: _World, state: str) -> None:
    world.report(state=state)
    with pytest.raises(ValidationError, match="reopen") as refused:
        await app.report_for_erasure(ORG, [NS], "rep-1")
    assert _refused(refused) == "report_not_open"
    for absent in (("other",), (NS,)):
        with pytest.raises(ValidationError):
            await app.report_for_erasure(ORG, list(absent), "rep-9")


@pytest.mark.parametrize(
    ("state", "assignee"), [("open", ""), ("needs_evidence", ""), ("taken", BOB)]
)
async def test_an_erasure_takes_an_open_request_and_hands_it_back_on_failure(
    world: _World, state: str, assignee: str
) -> None:
    world.report(state=state, assignee=assignee)
    world.person = OLGA
    report = await app.report_for_erasure(ORG, [NS], "rep-1")
    await app.take_for_erasure(report, ERASURE)
    row = world.rows["rep-1"]
    assert (row["state"], row["assignee"]) == ("taken", OLGA)
    assert json.loads(row["resolution_action"])["ref"] == ERASURE
    # Registration failed: the request is back as it was read.
    await app.release_for_erasure(report, ERASURE)
    row = world.rows["rep-1"]
    assert (row["state"], row["assignee"], row["resolution_action"]) == (state, assignee, "")


async def test_a_newer_erasure_takes_over_a_request_and_resolves_it(world: _World) -> None:
    older = rules.resolution_action_text("speaker_erasure", OTHER_ERASURE, "")
    world.report(state="taken", assignee=BOB, resolution_action=older)
    report = await app.report_for_erasure(ORG, [NS], "rep-1")
    await app.take_for_erasure(report, ERASURE)
    # The older erasure finds nothing; the newer resolves it.
    assert await app.finish_by_erasure(ORG, OTHER_ERASURE) == 0
    assert await app.finish_by_erasure(ORG, ERASURE) == 1
    assert world.rows["rep-1"]["state"] == "resolved"


async def test_a_take_after_another_change_is_refused_busy(world: _World) -> None:
    world.report()
    report = await app.report_for_erasure(ORG, [NS], "rep-1")
    world.rows["rep-1"]["version"] = 4
    with pytest.raises(OverloadedError):
        await app.take_for_erasure(report, ERASURE)


async def test_after_saga_of_an_erasure_with_no_request_writes_nothing(
    world: _World,
) -> None:
    await speaker_saga.after_saga(ORG, ERASURE)
    assert world.reads == 1 and world.inserts == []


async def test_the_audit_row_names_the_request_and_not_the_target() -> None:
    body = KnowledgeReportsRequestRemovalInput(
        org=ORG, namespace=NS, target={"source_uri": ADDRESS}, remove_what="item", note="secret"
    )
    subject = app.request_audit_subject(body, {"report_id": "rep-1", "state": "open"})
    assert subject == {"report_id": "rep-1", "remove_what": "item", "target_kind": "document"}


def test_the_removal_id_hashes_no_note() -> None:
    row = {
        **reports_app.blank_version(ORG, NS, ANA),
        "kind": "remove",
        "remove_what": "item",
        "target_kind": "document",
        "target_key": ADDRESS,
    }
    assert app._removal_report_id({**row, "problem": "a"}) == app._removal_report_id(
        {**row, "problem": "b"}
    )
    assert app._removal_report_id(row) != app._removal_report_id({**row, "reporter": BOB})
