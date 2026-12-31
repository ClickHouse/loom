"""`memory.update_by_id` with and without `disclosure` (`disclose_row`): the fields only a
disclosure takes are refused alone, a disclosure publishes the row as it is, a row kept in
its person's personal collection has no target to publish to, a row the caller is not
served answers as a missing id, a kept row whose value cannot be written back as it is is
refused at its preview, a preview stores nothing, a confirm stores the set its record names
before its write, a kept row's copy is a write of its key into the target, a copy the
target already states in another row records nothing, and a confirm sent again under its
idempotency key reaches the handler again. Each refusal comes before anything is stored."""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import DISCLOSURE_NO_TARGET_TEXT, PreconditionFailedError, ValidationError
from server.core.label_scope import ItemRef
from server.memory.api.models_crud import MemoryUpdateByIdInput
from server.memory.api.models_labels import Disclosure, DisclosurePreview
from server.memory.app import disclose_row, disclosure
from server.memory.domain.labels import RevisedRow
from server.memory.domain.provenance import class_from_trace
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.memory_rows import memory_head
from tests.unit.nesting_transports import wire

PERSON = "ana@acme.example"
P = ItemRef("kb-docs", "https://wiki.acme.example/p")
CONFIRM = {"disclosure": Disclosure(target="t", disclose_items=["p"]), "preview_sha256": "0" * 64}


def _input(**fields: Any) -> MemoryUpdateByIdInput:
    return MemoryUpdateByIdInput(org="acme", memory_id="m1", **fields)


# Fails when a preview hash or a dry run sent without a disclosure reaches the revision.
@pytest.mark.parametrize(
    ("fields", "field"),
    [({"preview_sha256": "0" * 64}, "preview_sha256"), ({"dry_run": True}, "dry_run")],
)
def test_a_disclosure_field_alone_is_refused(fields: dict[str, Any], field: str) -> None:
    with pytest.raises(ValidationError) as refused:
        disclose_row.refuse_without_disclosure(_input(value="Ship Friday.", **fields))
    assert refused.value.extra["field"] == field


# Fails when a revision without a disclosure field is refused.
def test_a_revision_alone_passes() -> None:
    disclose_row.refuse_without_disclosure(_input(value="Ship Friday."))


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each row id the handler read; the row read is kept in the caller's personal
    collection's shadow."""
    reads: list[str] = []

    async def read_row(input: MemoryUpdateByIdInput) -> Any:
        reads.append(input.memory_id)
        row = SimpleNamespace(
            namespace="col-me-ana~derived",
            input_namespaces=["kb", f"user:{PERSON}#kept"],
            memory_id=input.memory_id,
            version=1,
        )
        # A personal collection is no target, and no request names the caller.
        return disclose_row._Read(row, "", ())

    async def gate(op: str) -> None:
        return None

    monkeypatch.setattr(disclose_row, "_read_row", read_row)
    monkeypatch.setattr(disclose_row, "gate_row", gate)
    monkeypatch.setattr(disclosure.labels, "request_person", lambda: PERSON)
    return reads


def _disclose(input: MemoryUpdateByIdInput) -> Any:
    sent = input.disclosure
    assert sent is not None
    return asyncio.run(disclose_row.handle_disclosure_by_id(input, sent))


# Fails when a change to the row is written beside a disclosure, or read first.
@pytest.mark.parametrize("change", [{"value": "Ship Monday."}, {"tags": ["plan"]}])
def test_a_change_beside_a_disclosure_is_refused(read: list[str], change: dict[str, Any]) -> None:
    sent = Disclosure(target="col-me-ana")
    with pytest.raises(ValidationError) as refused:
        _disclose(_input(disclosure=sent, **change))
    assert refused.value.extra["field"] == next(iter(change))
    assert read == []


# Fails when a row kept in a personal collection is published, or refused as another
# target than the one it would be bound to.
@pytest.mark.parametrize("dry_run", [True, False])
def test_a_row_kept_in_a_personal_collection_has_no_target(read: list[str], dry_run: bool) -> None:
    sent = Disclosure(target="col-me-ana")
    with pytest.raises(ValidationError) as refused:
        _disclose(_input(disclosure=sent, dry_run=dry_run))
    assert refused.value.message == DISCLOSURE_NO_TARGET_TEXT
    assert refused.value.extra["field"] == "disclosure.target"
    assert read == ["m1"]


# Fails when a row the caller is not served answers apart from an id no namespace holds:
# its ledger row keeps the namespace that holds it.
def test_a_row_not_served_drops_its_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    dropped: list[bool] = []

    async def read_row(input: MemoryUpdateByIdInput) -> None:
        return None

    monkeypatch.setattr(disclose_row, "_read_row", read_row)
    monkeypatch.setattr(
        disclose_row.request_work, "drop_row_namespace", lambda: dropped.append(True)
    )
    out = _disclose(_input(disclosure=Disclosure(target="t"), dry_run=True))
    assert (out.updated, out.dry_run, dropped) == (False, True, [True])


@pytest.fixture
def kept(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The caller's own row kept in the target `t`'s shadow, the version memory.set is
    served, every check of the disclosure passed, beside no pinned row: each decision, each
    copy written (its namespace) and each record (the id it names), with the copy's write
    answering `copied`."""
    seen: dict[str, list[Any]] = {
        "decided": [],
        "stored": [],
        "written": [],
        "recorded": [],
        "closed": [],
    }
    row = SimpleNamespace(
        namespace="t~derived",
        input_namespaces=["kb", f"user:{PERSON}#kept"],
        reach_removed=[],
        memory_id="m1",
        version=1,
        value="Ship Friday.",
        value_text="",
        entities=[],
        confidence=1.0,
        source_trace="",
        source_class="asserted",
        memory_type="fact",
        tags=[],
        valid_at=None,
        valid_to=None,
        sensitivity="",
    )
    copied = SimpleNamespace(
        noop=False, merged_into_key="", memory_id="m2", _row={"memory_id": "m2", "namespace": "t"}
    )

    async def read_row(input: MemoryUpdateByIdInput) -> Any:
        return disclose_row._Read(row, "t", ())

    async def close_on_disclosure(org: str, memory_id: str, target: str) -> None:
        # With how many records were stored by then.
        seen["closed"].append((memory_id, target, len(seen["recorded"])))

    async def gate(op: str) -> None:
        return None

    async def beside_no_pin(r: Any, target: str) -> None:
        return None

    async def served_the_row(read: Any, target: str) -> bool:
        return True

    async def revised(org: str, r: Any) -> RevisedRow:
        return RevisedRow(items=(P,), kept=True, person=PERSON, home="t")

    async def decide(subject: Any, sent: Any, *, dry_run: bool, preview_sha256: Any) -> None:
        seen["decided"].append(dry_run)

    async def stored(subject: Any) -> Any:
        seen["stored"].append(seen["written"][:])
        return dataclasses.replace(subject, item_set_id=41)

    async def write(copy: Any, *, op: str, retry_what: str) -> Any:
        seen["written"].append(copy.namespace)
        return copied

    async def record(subject: Any, published: Any) -> None:
        seen["recorded"].append((published["memory_id"], subject.item_set_id))

    monkeypatch.setattr(disclose_row, "_read_row", read_row)
    monkeypatch.setattr(disclose_row, "gate_row", gate)
    monkeypatch.setattr(disclose_row, "_refuse_beside_pin", beside_no_pin)
    monkeypatch.setattr(disclose_row, "_confirm_serves_row", served_the_row)
    monkeypatch.setattr(disclose_row.labels, "revised_row", revised)
    # The input carries the row's type and tags, as `set_input_from_row` copies them.
    monkeypatch.setattr(
        disclose_row,
        "set_input_from_row",
        lambda r, **kw: SimpleNamespace(memory_type=r.memory_type, tags=list(r.tags), **kw),
    )
    monkeypatch.setattr(disclose_row, "handle_memory_set", write)
    monkeypatch.setattr(disclose_row.publish_requests, "close_on_disclosure", close_on_disclosure)
    monkeypatch.setattr(disclosure.labels, "request_person", lambda: PERSON)
    monkeypatch.setattr(disclosure, "decide", decide)
    monkeypatch.setattr(disclosure, "with_item_set", stored)
    monkeypatch.setattr(disclosure, "record", record)
    seen["copied"] = [copied]
    return seen


# Fails when a kept row's copy is not recorded under the id of the row it wrote, or its
# record names a set stored after the write.
def test_a_kept_rows_copy_is_recorded(kept: dict[str, list[Any]]) -> None:
    out = _disclose(_input(**CONFIRM))
    assert out.updated and kept["written"] == ["t"] and kept["recorded"] == [("m2", 41)]
    assert kept["stored"] == [[]]
    # The row's open requests to the target are published by the copy, once it is recorded.
    assert kept["closed"] == [("m1", "t", 1)]


def _published(monkeypatch: pytest.MonkeyPatch, target: str = "t", **cols: Any) -> Any:
    """The `memory.set` input that publishes a kept row of `cols` to `target`."""
    row = memory_head(
        org="acme",
        namespace="t~derived",
        memory_key="deploy-day",
        value="Ship Friday.",
        **{"input_namespaces": ["kb", f"user:{PERSON}#kept"], **cols},
    )
    sent: list[Any] = []

    async def write(copy: Any, *, op: str, retry_what: str) -> Any:
        sent.append(copy)
        return SimpleNamespace(noop=False, merged_into_key="", _row={"memory_id": "m2"})

    monkeypatch.setattr(disclose_row, "handle_memory_set", write)
    assert asyncio.run(disclose_row._publish_copy(row, target, (P,))) == {"memory_id": "m2"}
    (copy,) = sent
    return copy


# Fails when a kept row's copy is not a write of the row's key, as it stands, into the
# target: built with the row's own namespace beside the target, or without a field of the
# row.
def test_a_kept_rows_copy_is_a_write_of_its_key_into_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"agent": "a", "user_id": "ana", "session_id": "s1", "memory_type": "episodic"}
    copy = _published(monkeypatch, tags=["plan"], **row)
    assert (copy.org, copy.namespace, copy.agent, copy.user_id) == ("acme", "t", "a", "ana")
    assert (copy.session_id, copy.memory_type) == ("s1", "episodic")
    assert (copy.memory_key, copy.value, copy.tags) == ("deploy-day", "Ship Friday.", ["plan"])
    # The copy carries the row's label without its kept entry, and the items it discloses.
    assert (copy._label.entries, copy._disclosed) == (("kb",), (P,))
    # The namespace alone is named over the row's own: any other field of the row is not.
    head = memory_head(org="acme", namespace="t~derived", memory_key="deploy-day")
    with pytest.raises(TypeError):
        disclose_row.set_input_from_row(head, namespace="t", memory_key="other")


# Fails when a kept row's copy stores text from outside Loom as text its publisher stated,
# declares a class only the server decides, loses the marker that says its text was
# extracted, or hands the target's readers what a trace names.
@pytest.mark.parametrize(
    ("stored", "trace", "declared", "carried"),
    [
        ("external", "https://wiki.example.com/roadmap", "external", ""),
        ("imported", "curated_doc://gdrive:plans/roadmap", "imported", ""),
        ("derived", "", "derived", ""),
        ("", "", "imported", ""),  # a row that stores no class reads as copied text
        ("asserted", "wiki:plans/roadmap", None, ""),
        ("asserted", "correction:c1", None, ""),
        ("external", "conversation:s1", "external", ""),
        ("extracted", "conversation:s1", None, "conversation:"),
        ("extracted", "pipeline:set_from_messages|prompt=p1", None, "pipeline:set_from_messages"),
        ("observed", "observe.extract:event:k1>k2", None, "observe.extract:event"),
        ("observed", "observe.extract:hint", None, "observe.extract:"),
        # A pin that restates the value stores the trace it names and keeps the class.
        ("extracted", "https://wiki.example.com/plan", None, "conversation:"),
        ("extracted", "okf:plans/roadmap", None, "conversation:"),
        ("extracted", "observe.extract:event:k1>k2", None, "conversation:"),
        ("observed", "", None, "observe.extract:"),
    ],
)
def test_a_kept_rows_copy_keeps_its_class_and_names_no_source(
    monkeypatch: pytest.MonkeyPatch, stored: str, trace: str, declared: str | None, carried: str
) -> None:
    copy = _published(monkeypatch, source_class=stored, source_trace=trace)
    assert (copy.source_class, copy.source_trace) == (declared, carried)
    if stored in ("extracted", "observed"):
        assert class_from_trace(copy.source_trace) == stored


# Fails when the copy of a profile built from the target's memories loses the ids
# `memory.redact` finds it by, which leaves text built from a redacted memory served there,
# or when a copy no redaction finds by them carries them.
@pytest.mark.parametrize(
    ("target", "agent", "kept"), [("t", "-", True), ("u", "-", False), ("t", "a", False)]
)
def test_a_published_profile_names_the_memories_of_its_target_it_was_built_from(
    monkeypatch: pytest.MonkeyPatch, target: str, agent: str, kept: bool
) -> None:
    trace = "profile.fold:role:11111111-1111-1111-1111-111111111111"
    stored = {"memory_type": "profile", "source_class": "derived", "source_trace": trace}
    kept_only = [f"user:{PERSON}#kept"]  # a namespace entry stores the copy in the shadow
    copy = _published(monkeypatch, target, agent=agent, input_namespaces=kept_only, **stored)
    assert (copy.source_class, copy.source_trace) == ("derived", trace if kept else "")


# Fails when a disclosure through a request binds another target than the request's the
# call names, then the row's own, or, for its person alone, the newest request's: the
# person named in their own request publishes to its target as any holder does.
def test_a_disclosure_through_a_request_binds_the_requests_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(disclose_row.labels, "request_person", lambda: PERSON)
    row = SimpleNamespace(input_namespaces=[f"user:{PERSON}#kept"])
    other = SimpleNamespace(input_namespaces=["user:bea@example.com#kept"])
    assert disclose_row._bound_target(disclose_row._Read(row, "t", ("u",)), "u") == "u"
    assert disclose_row._bound_target(disclose_row._Read(row, "t", ("u",)), "t") == "t"
    assert disclose_row._bound_target(disclose_row._Read(row, "t", ("u",)), "w") == "t"
    assert disclose_row._bound_target(disclose_row._Read(other, "", ("u", "v")), "v") == "v"
    assert disclose_row._bound_target(disclose_row._Read(row, "", ()), "t") == ""
    # Its person is refused another target against the newest request's; anyone else is
    # answered as for a row it does not read.
    assert disclose_row._bound_target(disclose_row._Read(row, "", ("u", "v")), "w") == "u"
    assert disclose_row._bound_target(disclose_row._Read(other, "", ("u",)), "w") is None


# Fails when a copy merged into a row the target already holds is audited as a
# publication, or answered as one.
def test_a_copy_the_target_already_states_records_nothing(kept: dict[str, list[Any]]) -> None:
    kept["copied"][0].noop, kept["copied"][0].merged_into_key = True, "deploy-day"
    with pytest.raises(PreconditionFailedError) as refused:
        _disclose(_input(**CONFIRM))
    assert refused.value.extra["reason"] == "already_stated"
    assert refused.value.extra["memory_key"] == "deploy-day"
    assert kept["written"] == ["t"] and kept["recorded"] == [] and kept["closed"] == []


# Fails when a kept row whose value a copy cannot write back as it is reaches the
# preview, which no later preview could fix, or is refused ahead of the disclosure's own
# checks, whose order the refusals follow.
def test_a_value_a_copy_cannot_write_back_is_refused_at_the_preview(
    kept: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(disclose_row, "serves_unread_text", lambda row: True)
    with pytest.raises(HTTPException) as refused:
        _disclose(_input(disclosure=Disclosure(target="t"), dry_run=True))
    assert refused.value.status_code == 422
    assert kept["decided"] == [True] and kept["written"] == [] and kept["stored"] == []


# Fails when a preview stores the copy of its items, which no record would then name, or
# writes or records anything: a dry run, and a call sent without its preview's hash.
@pytest.mark.parametrize("fields", [{"dry_run": True}, {}])
def test_a_preview_stores_nothing(
    kept: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    preview = DisclosurePreview(item_count=1, preview_sha256="0" * 64)

    async def decide(subject: Any, sent: Any, *, dry_run: bool, preview_sha256: Any) -> Any:
        kept["decided"].append(dry_run)
        return preview

    monkeypatch.setattr(disclosure, "decide", decide)
    out = _disclose(_input(disclosure=Disclosure(target="t"), **fields))
    assert (out.updated, out.dry_run, out.disclosure_preview) == (False, True, preview)
    assert kept["stored"] == [] and kept["written"] == [] and kept["recorded"] == []


# Fails when a disclosure's confirm sent again under its idempotency key is served a stored
# answer in place of the handler's.
def test_a_keyed_confirm_sent_again_reaches_the_handler_again(
    kept: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`memory.update_by_id` as the registry declares it, its handler included, over HTTP
    behind the gates a probe passes (a viewer's write that leaves no audit row and asks no
    session protection): both sends reach `handle_memory_update_by_id`, which decides,
    copies and records each, the replay store holds nothing, and neither answer is marked
    a replay."""
    from server.memory.app.update import handle_memory_update_by_id

    op = dataclasses.replace(
        OPERATIONS_BY_NAME["memory.update_by_id"],
        required_role=Role.VIEWER,
        writes=True,
        audit=False,
        session_content=False,
    )
    assert op.handler is handle_memory_update_by_id
    from server.observability import events
    from server.transport import http

    committed: list[Any] = []

    async def write(event: Any) -> None:
        committed.append(event)

    # A disclosure serves mirrored items. Keep the required ledger write in the request tail.
    emit = http._emit_event
    wired = wire(monkeypatch, [op], tail=True)
    monkeypatch.setattr(http, "_emit_event", emit)
    monkeypatch.setattr(events, "write_marked_request_event", write)
    body = {
        "org": "o",
        "memory_id": "8c1d4d5e-3a3f-4c56-9a51-5d0c6b2f7a10",
        "disclosure": {"target": "t", "disclose_items": ["p"]},
        "preview_sha256": "0" * 64,
    }

    first, again = wired.post(op, body, "k"), wired.post(op, body, "k")

    assert first.status_code == again.status_code == 200, (first.text, again.text)
    assert first.json()["updated"] is True and again.json()["updated"] is True
    assert "X-Idempotent-Replay" not in first.headers
    assert "X-Idempotent-Replay" not in again.headers
    assert first.json()["mirrored"] is True and again.json()["mirrored"] is True
    assert [event.mirror_marked for event in committed] == [True, True]
    assert wired.stored == {}
    assert kept["decided"] == [False, False] and kept["written"] == ["t", "t"]
    assert kept["recorded"] == [("m2", 41), ("m2", 41)]
