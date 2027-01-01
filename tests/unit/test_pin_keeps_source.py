"""A memory.pin that restates the live value keeps each source field of the row its
request does not change: the trace, the class and the resource id, and the grade and the
evidence that go with the trace and the resource id. A field a request may carry, sent
back as the row holds it, is kept, not named, and so is the class a read of a decision
row names with the people of its record. A pin of another value and a memory.set store
what their request says."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.core.hashing import served_content_sha256
from server.knowledge.domain import citation_pointer
from server.live.domain.proven import ProvenValue, record_key, record_tags, table_tags
from server.live.store import proven as proven_store
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_user_corrections import UserCorrectionsAcceptInput
from server.memory.app import decision_trust, get_output, user_corrections_ops
from server.memory.app import write as write_mod
from server.memory.app.handlers import handle_memory_pin
from server.memory.domain.delete_marks import (
    amend_trace,
    copy_rule_trace,
    correction_trace,
    move_trace,
    proven_trace,
    set_aside_trace,
    trace_body,
)
from server.memory.domain.grounding import CITED, VERBATIM
from server.memory.domain.memory_types import PROVEN_QUERY
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.memory_store import MemoryStore, Recorded, wire_memory_store
from tests.unit.test_decision_trust import _classed_record, records  # noqa: F401 — the fixture

KEY, VALUE = "runbook/deploy", "Deploys freeze on Friday."
RULE = copy_rule_trace("r1", 1)
PLAN = correction_trace("c1", "price")
PROVEN = proven_trace("0123456789ab")
# A trace a caller may send: no prefix of the server's, and no class of its own.
NOTES = "handover-notes"
# A rule's copy: the class and the resource its run stored.
COPY = {"source_class": "imported", "source_resource_id": "doc-1"}
# The references of a row graded `cited`: one revision of the document it names.
CITATIONS = citation_pointer.wrap(
    [
        {
            "kind": "document",
            "namespace": "n",
            "key": "doc-1",
            "version": 3,
            "sha256": "a" * 64,
            "doc_sha256": "b" * 64,
            "recheck": [f"0:24:{'c' * 64}"],
            "missed": 0,
        }
    ]
)
# The columns a pin that restates an unpinned row writes anew. A pin is a revision, so it
# also resets the columns of `REVISION_RESETS` its write does not set, `temporal_anchor`
# and `temporal_confidence` among them, which the rows of these cases hold at their reset
# values. Every other column of the new version holds what the live row held.
PIN_MOVES = {
    "version",
    "updated_at",
    "pinned",
    "pinned_by",
    "reinforcement_count",
    "last_reinforced_at",
    "mentioned_at",
}


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> tuple[MemoryStore, Recorded]:
    store = MemoryStore()
    return store, wire_memory_store(monkeypatch, store)


@pytest.fixture
def store(wired: tuple[MemoryStore, Recorded]) -> MemoryStore:
    return wired[0]


def _input(**fields: Any) -> MemorySetInput:
    identity = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u"}
    return MemorySetInput(
        **{
            **identity,
            "memory_key": KEY,
            "value": VALUE,
            "classify": False,
            "wait_for_verdict": True,
            **fields,
        }
    )


def _head(store: MemoryStore, key: str = KEY) -> dict[str, Any]:
    head = store.head(memory_key=key)
    assert head is not None
    return dict(head)


async def _stored(store: MemoryStore, trace: str, **fields: Any) -> dict[str, Any]:
    """The live row a write of the server's stores under `trace`, as a copy rule's run, an
    accepted plan and the live plane store theirs."""
    write = _input(**fields)
    write._trace = trace
    await write_mod.handle_memory_set(write)
    return _head(store, write.memory_key)


async def _published(
    store: MemoryStore, trace: str = PLAN, declared: str = "derived", **fields: Any
) -> dict[str, Any]:
    """The live row an accepted correction plan publishes: its trace, the class `derived`,
    the first cited document, and the grade `cited` with the references. Under another
    `trace` and class, a row of that source with the same document and grade."""
    write = _input(source_class=declared, source_resource_id="doc-1", **fields)
    write._trace, write._grounding, write._evidence = trace, CITED, CITATIONS
    await write_mod.handle_memory_set(write)
    return _head(store)


def _source(row: dict[str, Any]) -> tuple[str, str, str]:
    return row["source_trace"], row["source_class"], row["source_resource_id"]


def _moved(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    """The columns whose value differs between two versions of a row."""
    return {c for c in after if after[c] != before[c]}


@pytest.mark.parametrize(
    ("trace", "declared", "stored"),
    [
        (RULE, "imported", "imported"),
        (RULE, "external", "external"),
        (PLAN, "derived", "derived"),
        ("conversation:t1", None, "extracted"),
        ("observe.record", None, "observed"),
        ("", None, "asserted"),
    ],
)
async def test_a_pin_of_the_live_value_keeps_the_rows_source(
    wired: tuple[MemoryStore, Recorded], trace: str, declared: str | None, stored: str
) -> None:
    store, recorded = wired
    before = await _stored(store, trace, source_class=declared, source_resource_id="doc-1")
    assert _source(before) == (trace, stored, "doc-1")
    out = await handle_memory_pin(_input())
    after = _head(store)
    assert out.pinned and out.version == after["version"] > before["version"]
    assert _source(after) == (trace, stored, "doc-1")
    assert _moved(before, after) == PIN_MOVES
    # The write's receipt names the class the row stores.
    assert recorded.audit[-1]["subject"]["source_class"] == stored


async def test_a_pin_of_the_value_as_a_read_serves_it_keeps_the_rows_source_and_grade(
    store: MemoryStore,
) -> None:
    """A ClickHouse read serves an object without its null members, so the value a
    caller reads and pins has another hash than the text the row stores. The pin keeps
    the source fields and the grade; for the rest of the write the value is a changed
    one, so the reinforcement count a restatement raised restarts."""
    written, served = {"day": "Friday", "until": None}, {"day": "Friday"}
    before = await _published(store, value=written)
    await handle_memory_pin(_input(value=written))
    assert (before["reinforcement_count"], _head(store)["reinforcement_count"]) == (1, 2)
    # The store double serves a row's stored text: set it to what the read serves.
    store.versions[-1]["value"] = json.dumps(served)
    assert before["content_sha256"] != served_content_sha256(served)
    await handle_memory_pin(_input(value=served, source_resource_id="doc-1"))
    after = _head(store)
    assert json.loads(after["value"]) == served
    assert _source(after) == (PLAN, "derived", "doc-1")
    assert (after["grounding"], after["evidence"]) == (CITED, CITATIONS)
    assert after["reinforcement_count"] == 1


async def test_a_pin_that_names_a_class_stores_it_and_keeps_the_rest(store: MemoryStore) -> None:
    await _stored(store, RULE, **COPY)
    await handle_memory_pin(_input(source_class="external"))
    assert _source(_head(store)) == (RULE, "external", "doc-1")


@pytest.mark.parametrize(
    ("named", "source"),
    [
        # A trace the request names is the caller's, and decides the class.
        ({"source_trace": "conversation:t9"}, ("conversation:t9", "extracted", "doc-1")),
        ({"source_resource_id": "doc-2"}, (RULE, "imported", "doc-2")),
        (
            {"source_trace": "t", "source_class": "derived", "source_resource_id": "doc-2"},
            ("t", "derived", "doc-2"),
        ),
    ],
)
async def test_a_pin_keeps_the_trace_and_the_resource_id_it_does_not_name(
    store: MemoryStore, named: dict[str, str], source: tuple[str, str, str]
) -> None:
    await _stored(store, RULE, **COPY)
    await handle_memory_pin(_input(**named))
    assert _source(_head(store)) == source


@pytest.mark.parametrize(
    ("stored", "declared", "named", "decided"),
    [
        ("", None, "conversation:t9", "extracted"),
        (RULE, "imported", "okf:runbooks/deploy.md", "imported"),
        ("", "external", NOTES, "asserted"),
    ],
    ids=["asserted-row", "imported-row-import-trace", "external-row-plain-trace"],
)
async def test_a_pin_that_names_a_trace_stores_the_class_a_set_with_it_stores(
    store: MemoryStore, stored: str, declared: str | None, named: str, decided: str
) -> None:
    """No version stores a trace beside the class of another one."""
    before = await _stored(store, stored, source_class=declared, source_resource_id="doc-1")
    assert before["source_class"] == (declared or "asserted")
    await handle_memory_pin(_input(source_trace=named))
    pinned = _source(_head(store))
    assert pinned == (named, decided, "doc-1")
    await write_mod.handle_memory_set(_input(source_trace=named))
    assert _source(_head(store)) == (named, decided, "")


@pytest.mark.parametrize(
    "sent", [{}, {"source_resource_id": "doc-1"}], ids=["unnamed", "sent-back"]
)
async def test_a_pin_keeps_the_grade_and_the_citations_with_the_resource_id(
    store: MemoryStore, sent: dict[str, str]
) -> None:
    """A caller that pins a row it read sends the row's resource id back: it names no other."""
    before = await _published(store)
    assert (before["grounding"], before["evidence"]) == (CITED, CITATIONS)
    await handle_memory_pin(_input(**sent))
    after = _head(store)
    assert _source(after) == (PLAN, "derived", "doc-1")
    assert (after["grounding"], after["evidence"]) == (CITED, CITATIONS)
    assert _moved(before, after) == PIN_MOVES


@pytest.mark.parametrize(
    "sent",
    [
        {"source_trace": NOTES},
        {"source_trace": NOTES, "source_resource_id": "doc-1"},
        {"source_trace": NOTES, "source_resource_id": "doc-1", "source_class": "imported"},
    ],
    ids=["trace", "trace-and-id", "trace-id-and-class"],
)
async def test_a_pin_that_sends_back_the_rows_trace_keeps_the_class_and_the_grade(
    store: MemoryStore, sent: dict[str, str]
) -> None:
    """A caller that pins a row it read sends the row's trace back: it names no other, so
    the class is the stored one and not the one the trace gives a write."""
    before = await _published(store, NOTES, "imported")
    assert _source(before) == (NOTES, "imported", "doc-1")
    await handle_memory_pin(_input(**sent))
    after = _head(store)
    assert _source(after) == (NOTES, "imported", "doc-1")
    assert (after["grounding"], after["evidence"]) == (CITED, CITATIONS)
    assert _moved(before, after) == PIN_MOVES


async def test_a_pin_that_sends_back_the_rows_source_and_names_a_class_keeps_the_grade(
    store: MemoryStore,
) -> None:
    """The grade and the evidence are about the trace and the resource id, which the pin
    stores as the row holds them: the class the request names changes neither."""
    before = await _published(store, NOTES, "imported")
    sent = {"source_trace": NOTES, "source_resource_id": "doc-1", "source_class": "external"}
    await handle_memory_pin(_input(**sent))
    after = _head(store)
    assert _source(after) == (NOTES, "external", "doc-1")
    assert (after["grounding"], after["evidence"]) == (CITED, CITATIONS)
    assert _moved(before, after) == PIN_MOVES | {"source_class"}


async def test_a_pin_that_sends_back_the_rows_trace_with_another_resource_id_stores_no_grade(
    store: MemoryStore,
) -> None:
    """The trace sent back names no other, so the class is the stored one; the grade and
    the evidence are about the resource the pin replaces."""
    before = await _published(store, NOTES, "imported")
    await handle_memory_pin(_input(source_trace=NOTES, source_resource_id="doc-2"))
    after = _head(store)
    assert _source(after) == (NOTES, "imported", "doc-2")
    assert (after["grounding"], after["evidence"]) == ("", "")
    assert _moved(before, after) == PIN_MOVES | {"source_resource_id", "grounding", "evidence"}


@pytest.mark.parametrize(
    ("named", "source"),
    [
        ({"source_resource_id": "doc-2"}, (PLAN, "derived", "doc-2")),
        ({"source_trace": "conversation:t9"}, ("conversation:t9", "extracted", "doc-1")),
    ],
    ids=["resource-id", "trace"],
)
async def test_a_pin_that_names_another_source_stores_no_grade_of_the_one_it_replaces(
    store: MemoryStore, named: dict[str, str], source: tuple[str, str, str]
) -> None:
    await _published(store)
    await handle_memory_pin(_input(**named))
    after = _head(store)
    assert _source(after) == source
    assert (after["grounding"], after["evidence"]) == ("", "")


async def test_a_pin_that_names_another_trace_stores_no_quote_of_the_one_it_replaces(
    store: MemoryStore,
) -> None:
    """An extracted row's grade and quote are about its conversation. A pin that names
    another trace stores what a memory.set with that trace stores."""
    write = _input()
    write._trace, write._grounding, write._evidence = "conversation:t1", VERBATIM, "friday"
    await write_mod.handle_memory_set(write)
    before = _head(store)
    assert _source(before) == ("conversation:t1", "extracted", "")
    assert (before["grounding"], before["evidence"]) == (VERBATIM, "friday")
    await handle_memory_pin(_input(source_trace=NOTES))
    pinned = _head(store)
    assert _source(pinned) == (NOTES, "asserted", "")
    assert (pinned["grounding"], pinned["evidence"]) == ("", "")
    await write_mod.handle_memory_set(_input(source_trace=NOTES))
    head = _head(store)
    assert _source(head) == _source(pinned)
    assert (head["grounding"], head["evidence"]) == ("", "")


async def test_a_pin_may_not_name_a_class_the_server_decides(store: MemoryStore) -> None:
    before = await _stored(store, RULE, **COPY)
    with pytest.raises(ValidationError, match="decided by the server"):
        await handle_memory_pin(_input(source_class="asserted"))
    assert _head(store) == before


async def test_a_pin_of_a_proven_record_keeps_the_live_planes_trace(store: MemoryStore) -> None:
    record = {
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "memory_type": PROVEN_QUERY,
        "value": {"statement": "SELECT count() FROM orders WHERE day = {day:Date}"},
        "tags": ["live:orders"],
    }
    before = await _stored(store, PROVEN, source_class="derived", **record)
    await handle_memory_pin(_input(**record))
    after = _head(store)
    assert _source(after) == _source(before) == (PROVEN, "derived", "")
    assert (after["memory_type"], after["pinned"]) == (PROVEN_QUERY, 1)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("sends_tags", [True, False], ids=["tags-sent-back", "no-tags"])
async def test_a_pinned_proven_record_is_offered_when_its_pin_sent_back_its_tags(
    store: MemoryStore, tmp_path: Path, sends_tags: bool
) -> None:
    """The offer's candidates read runs on the version the pin stored: it selects a record
    by its type, the live plane's trace, its registration and its `live-table:` tags. A
    pin stores the plain tags of its request, so one that sends none reads no offer."""
    value = ProvenValue(
        statement="SELECT count() FROM shop.orders WHERE day = {p1:String}",
        params=[{"name": "p1", "type": "String"}],
        example={"p1": "Friday"},
        statement_digest="d" * 64,
        shape="5" * 64,
        tables=["shop.orders"],
        registration="n/orders",
        source_id="src-1",
        columns=[("count()", "UInt64")],
        run="0123456789ab",
    )
    record = {
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "memory_key": record_key("orders", value.shape, "run-1"),
        "memory_type": PROVEN_QUERY,
        "value": value.model_dump(mode="json"),
        "tags": record_tags("orders", value.tables),
    }
    await _stored(store, PROVEN, source_class="derived", **record)
    await handle_memory_pin(_input(**record | ({} if sends_tags else {"tags": []})))
    pinned = _head(store, record["memory_key"])
    assert pinned["pinned"] == 1 and _source(pinned) == (PROVEN, "derived", "")
    ch = KeptCH(tmp_path, ddl("memory"))
    await ch.insert("loom.memory", [pinned])
    tags = table_tags(value.tables)
    offered = await proven_store.example_keys("o", "n", "orders", "src-1", tags, ch=ch)  # type: ignore[arg-type]
    assert offered == ([record["memory_key"]] if sends_tags else [])


async def test_the_pin_an_accepted_correction_makes_of_a_row_keeps_its_source(
    store: MemoryStore,
) -> None:
    """`memory.user_corrections.accept` pins a row that states the correction as the row
    stands: its value, type and tags, and no source field."""
    before = await _stored(store, RULE, **COPY)
    row = await store.get_by_id(before["memory_id"], org="o", namespace="n")
    assert row is not None
    accept = UserCorrectionsAcceptInput(
        org="o", namespace="n", agent="a", offer_id=f"uc_{'0' * 16}", apply_to="team"
    )
    out = await user_corrections_ops._pin_covered(accept, row)
    after = _head(store)
    assert out is not None and (out.status, after["pinned"]) == ("pinned", 1)
    assert _source(after) == (RULE, "imported", "doc-1")
    assert _moved(before, after) == PIN_MOVES


@pytest.mark.parametrize(
    ("stored", "kept"),
    [
        (set_aside_trace(RULE), RULE),
        (move_trace(PLAN, "8f14e45f-ceea-467f-a9d3-1f5f2c1b7a10", "old/key"), PLAN),
        (amend_trace("conversation:t1"), "conversation:t1"),
    ],
)
async def test_the_kept_trace_is_the_one_a_new_version_of_the_row_carries(
    store: MemoryStore, stored: str, kept: str
) -> None:
    """The prefix or marker of the write that stored the version stays on that version."""
    before = await _stored(store, stored, **COPY)
    assert before["source_trace"] == stored
    await handle_memory_pin(_input())
    assert _source(_head(store)) == (kept, "imported", "doc-1")


@pytest.mark.parametrize(
    "stored",
    [set_aside_trace(NOTES), move_trace(NOTES, "8f14e45f-ceea-467f-a9d3-1f5f2c1b7a10", "old/key")],
    ids=["set-aside", "moved"],
)
async def test_the_trace_a_read_serves_sent_back_is_the_one_the_pin_keeps(
    store: MemoryStore, stored: str
) -> None:
    """memory.get serves a trace without memory.set_aside's prefix and the move marker
    (`trace_body`), as a new version of the row carries it: sent back, it names no other
    trace, so the class is the stored one."""
    before = await _stored(store, stored, **COPY)
    served = trace_body(before["source_trace"])
    assert served == NOTES != before["source_trace"]
    await handle_memory_pin(_input(source_trace=served))
    assert _source(_head(store)) == (NOTES, "imported", "doc-1")


async def test_a_pin_of_a_row_that_stores_no_class_stores_none(store: MemoryStore) -> None:
    """A read names such a row `imported`; the pin leaves it one."""
    await _stored(store, RULE, **COPY)
    store.versions[-1]["source_class"] = ""
    await handle_memory_pin(_input())
    assert _source(_head(store)) == (RULE, "", "doc-1")


def _record(read: SimpleNamespace, source_class: str | None) -> None:
    """The active record the read `read` finds for the decision at `KEY`, its writer's,
    which stores `source_class`: '' for a record that stores none, None for no record."""
    writer = {"memory_key": KEY, "agent": "a", "user_id": "u", "session_id": "-"}
    read.by_ns = {} if source_class is None else {"n": [_classed_record(writer, source_class)]}


async def _decision(store: MemoryStore, row_class: str) -> dict[str, Any]:
    """The live decision row at `KEY`, stored with `row_class`: a model's inference, or
    '' for a row that stores no class."""
    before = await _stored(store, "", source_class="derived", memory_type="decision")
    assert (before["memory_type"], before["source_class"]) == ("decision", "derived")
    store.versions[-1]["source_class"] = row_class
    return _head(store)


async def _class_a_get_names(store: MemoryStore, stored: dict[str, Any]) -> str:
    """The class memory.get names for the `stored` row read with its record's people."""
    row = await store.get_by_id(stored["memory_id"], org="o", namespace="n")
    assert row is not None
    out = get_output.row_output(row, sha="", canonical_key=None, duplicate_of="", superseded_by="")
    read = await decision_trust.row_trust("o", row, ["owner"])
    decision_trust.apply_row_trust(out, read, upstream_state="not_applicable")
    return out.source_class


@pytest.mark.parametrize(
    ("row_class", "record_class", "sent", "pin_reads"),
    [
        ("derived", "external", "external", 1),
        ("derived", "imported", "imported", 1),
        # A row that stores no class is read as copied text, `imported` under any record
        # and under none: the pin knows it from the row.
        ("", "external", "imported", 0),
        ("", "derived", "imported", 0),
        ("", "", "imported", 0),
        ("", None, "imported", 0),
        # A row that stores `external` under a record that stores `imported`: the pin
        # keeps `external`, and with it the row's hold, with no record read.
        ("external", "imported", "imported", 0),
    ],
)
async def test_a_pin_that_sends_back_the_class_a_read_names_keeps_the_stored_one(
    store: MemoryStore,
    records: SimpleNamespace,  # noqa: F811
    row_class: str,
    record_class: str | None,
    sent: str,
    pin_reads: int,
) -> None:
    """memory.get names, on a decision row read with its record's people, the copied
    class that record is read by, and a caller that pins the row it read sends that class
    back. Fails when the pin stores the class the read named, so that a row written in
    Loom is stored as copied text and a held row as one that is not held, or changes any
    other column a pin keeps."""
    _record(records, record_class)
    before = await _decision(store, row_class)
    assert await _class_a_get_names(store, before) == sent != row_class
    out = await handle_memory_pin(_input(memory_type="decision", source_class=sent))
    after = _head(store)
    assert out.pinned and after["version"] > before["version"]
    assert after["source_class"] == row_class
    assert _moved(before, after) == PIN_MOVES
    # The read's own record read, then the pin's where the row does not tell the class.
    assert records.calls == [("n", [KEY])] * (1 + pin_reads)


@pytest.mark.parametrize("record_class", ["external", "derived", "", None, "unread"])
async def test_a_pin_that_restates_an_external_decision_row_and_names_imported_keeps_it(
    store: MemoryStore,
    records: SimpleNamespace,  # noqa: F811
    record_class: str | None,
) -> None:
    """A read names `imported` for an `external` decision row only under a record that
    stores it, and the record a pin finds can be another, or unread. Fails when a pin
    that names `imported` then stores it: the row would leave memory.ask's hold on a
    class a read may have named. The pin reads no record, so it notes no failed read."""
    _record(records, None if record_class == "unread" else record_class)
    before = await _decision(store, "external")
    if record_class == "unread":
        records.error = ConnectionError("records")
    with degradations.scoped():
        await handle_memory_pin(_input(memory_type="decision", source_class="imported"))
        notes = degradations.current()
    after = _head(store)
    assert after["source_class"] == "external"
    assert _moved(before, after) == PIN_MOVES
    assert (records.calls, notes) == ([], [])


async def test_a_pin_that_sends_imported_for_a_row_of_no_class_keeps_none(
    store: MemoryStore,
    records: SimpleNamespace,  # noqa: F811
) -> None:
    """Every read names a row that stores no class `imported`, a row of any type. Fails
    when a pin that sends that class back stores it on a row that is no decision, or
    reads a decision record to tell."""
    _record(records, "external")
    await _stored(store, "", source_class="derived", memory_type="semantic")
    store.versions[-1]["source_class"] = ""
    before = _head(store)
    await handle_memory_pin(_input(memory_type="semantic", source_class="imported"))
    after = _head(store)
    assert after["source_class"] == ""
    assert _moved(before, after) == PIN_MOVES
    assert records.calls == []


async def test_a_pin_that_names_imported_for_an_external_row_of_another_type_stores_it(
    store: MemoryStore,
    records: SimpleNamespace,  # noqa: F811
) -> None:
    """A read names `imported` over a stored `external` only with a decision record's
    people, so the rule that keeps `external` is a decision row's. Fails when a pin of a
    row of another type that names `imported` keeps `external`, or reads a record."""
    _record(records, "imported")
    before = await _stored(store, "", source_class="external", memory_type="semantic")
    await handle_memory_pin(_input(memory_type="semantic", source_class="imported"))
    after = _head(store)
    assert after["source_class"] == "imported"
    assert _moved(before, after) == PIN_MOVES | {"source_class"}
    assert records.calls == []


async def test_a_pin_that_names_imported_and_another_trace_stores_it_over_external(
    store: MemoryStore,
    records: SimpleNamespace,  # noqa: F811
) -> None:
    """Another trace is the caller's word on where the text came from, so the class the
    request names is stored, as on any write: the way a caller that means `imported`
    says so. Fails when the rule that keeps a decision row's `external` is read before
    the trace."""
    _record(records, "imported")
    await _decision(store, "external")
    await handle_memory_pin(
        _input(memory_type="decision", source_class="imported", source_trace=NOTES)
    )
    assert _source(_head(store)) == (NOTES, "imported", "")
    assert records.calls == []


@pytest.mark.parametrize(
    ("record_class", "sent"),
    [
        # The read names `external`: `imported` is the request's own.
        ("external", "imported"),
        ("imported", "external"),
        # A record written in Loom, one that stores no class, and no record: the read
        # names the row's class.
        ("derived", "external"),
        ("", "imported"),
        (None, "external"),
    ],
)
async def test_a_pin_that_names_a_class_the_read_does_not_name_stores_it(
    store: MemoryStore,
    records: SimpleNamespace,  # noqa: F811
    record_class: str | None,
    sent: str,
) -> None:
    """Fails when a pin of a decision row that names a class no read of the row names
    keeps the stored one: a class the request names is stored, as on any write."""
    _record(records, record_class)
    before = await _decision(store, "derived")
    assert await _class_a_get_names(store, before) != sent
    await handle_memory_pin(_input(memory_type="decision", source_class=sent))
    after = _head(store)
    assert after["source_class"] == sent
    assert _moved(before, after) == PIN_MOVES | {"source_class"}
    # The read's own record read, then the pin's.
    assert records.calls == [("n", [KEY])] * 2


async def test_a_pin_whose_record_read_fails_stores_the_class_it_names(
    store: MemoryStore,
    records: SimpleNamespace,  # noqa: F811
) -> None:
    """Fails when a pin that could not read the record keeps the stored class: without
    that read the class it sends is not known to be a read's, so it is stored, as on any
    write, and the answer says the people were not read."""
    _record(records, "external")
    before = await _decision(store, "derived")
    records.error = ConnectionError("records")
    with degradations.scoped():
        await handle_memory_pin(_input(memory_type="decision", source_class="external"))
        notes = degradations.current()
    after = _head(store)
    assert after["source_class"] == "external"
    assert _moved(before, after) == PIN_MOVES | {"source_class"}
    assert notes == ["decision_trust: people_unread (ConnectionError)"]


@pytest.mark.parametrize(
    ("memory_type", "sent", "stored"),
    [
        # A row of another type: the class it names is stored.
        ("semantic", "external", "external"),
        # A decision whose pin names no class, or the stored one.
        ("decision", None, "derived"),
        ("decision", "derived", "derived"),
    ],
    ids=["another-type", "no-class", "stored-class"],
)
async def test_only_a_decisions_pin_that_names_another_class_reads_the_record(
    store: MemoryStore,
    records: SimpleNamespace,  # noqa: F811
    memory_type: str,
    sent: str | None,
    stored: str,
) -> None:
    """Fails when a pin of a row that is no decision, or one that names no class or the
    class the row stores, reads a decision record."""
    _record(records, "external")
    await _stored(store, "", source_class="derived", memory_type=memory_type)
    await handle_memory_pin(_input(memory_type=memory_type, source_class=sent))
    assert _head(store)["source_class"] == stored
    assert records.calls == []


@pytest.mark.parametrize(
    ("row_class", "sent"),
    [
        # A record adds a copied class to a read and no other.
        ("asserted", "derived"),
        # A row read as `imported` is read so under any record.
        ("imported", "external"),
        ("", "external"),
    ],
    ids=["names-derived", "imported-row", "row-of-no-class"],
)
async def test_a_pin_that_names_a_class_no_record_adds_to_a_read_stores_it_and_reads_none(
    store: MemoryStore,
    records: SimpleNamespace,  # noqa: F811
    row_class: str,
    sent: str,
) -> None:
    """Fails when a pin of a decision row reads its record for a class no record adds to
    a read of the row, or keeps the stored class: the request names it, as on any write."""
    _record(records, "external")
    before = await _decision(store, row_class)
    await handle_memory_pin(_input(memory_type="decision", source_class=sent))
    after = _head(store)
    assert after["source_class"] == sent
    assert _moved(before, after) == PIN_MOVES | {"source_class"}
    assert records.calls == []


async def test_a_set_that_sends_the_class_a_read_names_stores_it(
    store: MemoryStore,
    records: SimpleNamespace,  # noqa: F811
) -> None:
    """Fails when a memory.set of the live value, which states where its text came from,
    keeps the stored class or reads a decision record."""
    _record(records, "external")
    await _decision(store, "derived")
    await write_mod.handle_memory_set(_input(memory_type="decision", source_class="external"))
    assert _head(store)["source_class"] == "external"
    assert records.calls == []


async def test_a_pin_of_another_value_stores_what_its_request_says(store: MemoryStore) -> None:
    await _stored(store, RULE, **COPY)
    await handle_memory_pin(_input(value="Deploys freeze on Thursday."))
    assert _source(_head(store)) == ("", "asserted", "")
    await handle_memory_pin(
        _input(value="No freeze.", source_trace="conversation:t9", source_resource_id="doc-2")
    )
    assert _source(_head(store)) == ("conversation:t9", "extracted", "doc-2")


@pytest.mark.parametrize("say", [{}, {"pinned": True}], ids=["set", "set-pinned"])
async def test_a_set_of_the_live_value_stores_what_its_request_says(
    store: MemoryStore, say: dict[str, Any]
) -> None:
    await _stored(store, RULE, **COPY)
    await write_mod.handle_memory_set(_input(**say))
    assert _source(_head(store)) == ("", "asserted", "")


async def test_a_set_of_a_pinned_rows_value_stores_what_its_request_says(
    store: MemoryStore,
) -> None:
    """The restatement keeps the pin, and is its writer's own statement of the text."""
    await _stored(store, RULE, **COPY)
    await handle_memory_pin(_input())
    await write_mod.handle_memory_set(_input())
    head = _head(store)
    assert head["pinned"] == 1 and _source(head) == ("", "asserted", "")
