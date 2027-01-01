"""An issue thread a source worker sends as one record (`application/vnd.loom.issue-thread+json`)
by put or in a put_batch: composed on the server as a native tracker's issue is, a turn
per comment and per field change, once every live process runs the gate. The record a
table reader builds from a row composes the copy the same record sent by hand does. The
registry, the lease table and the documents are the worker ops' in memory."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.core.errors import LoomServerError, OverloadedError
from server.knowledge.api.models_source_worker import (
    THREAD_ENTRIES_MAX,
    KnowledgeSourceWorkerPutBatchInput,
    KnowledgeSourceWorkerPutInput,
)
from server.knowledge.api.ops_source_worker import knowledge_source_worker_put_batch
from server.knowledge.app import discussion_writes, ingest_lane, worker_threads
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import unfurl as unfurl_app
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import access_list, email_thread, issue_thread
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.sources import mirror_uri_suffix
from server.knowledge.domain.unfurl import UnfurlConfig
from server.knowledge.store import documents as documents_repo
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.unit import test_keep_out_content as kept
from tests.unit import test_source_worker_mirrored as mirrored
from tests.unit import test_source_worker_ops as ops
from tests.unit import test_source_worker_put_batch as batches
from tests.unit import test_worker_unfurl_writes as unfurls
from tests.unit.clock_fake import ManualClock
from tests.unit.test_source_worker_mirrored import mirror as mirror  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import suite as suite  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture
from tests.unit.test_source_worker_put_batch import lane as lane  # the fixture
from tests.unit.test_worker_unfurl_writes import pages as pages  # the fixture

_WORKER = Path(__file__).resolve().parents[2] / "source_worker"

ANA = {"name": "Ana Ruiz", "email": "Ana.Ruiz@example.com", "non_human": False}
BOT = {"name": "triage-bot", "email": "", "non_human": True}
# One issue: its head, its body, a comment, a hidden comment and two field changes.
RECORD: dict[str, Any] = {
    "number": "ENG-7",
    "title": "Export fails on large tables",
    "state": "In progress",
    "labels": ["export"],
    "author": ANA,
    "opened_at": "2026-02-01T09:00:00+00:00",
    "url": "https://tracker.example.com/ENG-7",
    "body": "The nightly export stops at 2 GB.",
    "comments": [
        {
            "author": BOT,
            "created_at": "2026-02-01T10:00:00+00:00",
            "url": "https://tracker.example.com/ENG-7#c1",
            "body": "Linked to the storage alert.",
        },
        {"author": ANA, "created_at": "2026-02-01T11:00:00+00:00", "body": "x", "hidden": True},
    ],
    "events": [
        {
            "field": "status",
            "from": "Todo",
            "to": "In progress",
            "actor": ANA,
            "at": "2026-02-02T08:00:00+00:00",
        },
        {
            "field": "assignee",
            "from": "",
            "to": "Ben Ode",
            "actor": BOT,
            "at": "2026-02-02T09:00:00+00:00",
            "id": "ev-2",
        },
    ],
}


def _thread(record: Any = None, document_id: str = "page-1", **fields: Any) -> dict[str, Any]:
    """A put, or a batch entry, of `record` (RECORD by default) as its JSON text."""
    text = record if isinstance(record, str) else json.dumps(RECORD if record is None else record)
    return {
        "document_id": document_id,
        "revision": "r1",
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "title": "",
        "mime_type": issue_thread.MEDIA_TYPE,
        "payload": text,
        **fields,
    }


def _open(world: ops._World) -> None:
    world.fleet.add(issue_thread.ISSUE_THREAD_SHAPE_MIGRATION)


@pytest.fixture
def maps(monkeypatch: pytest.MonkeyPatch) -> dict[str, TurnMap]:
    """Each turn map a write stored, by its copy's address."""
    stored: dict[str, TurnMap] = {}

    async def record_turn_map(row: Any, turn_map: Any) -> None:
        stored[row["source_uri"]] = turn_map

    monkeypatch.setattr(discussion_writes, "record_turn_map", record_turn_map)
    return stored


def test_a_record_is_composed_as_a_native_issue_with_a_turn_per_comment_and_change(
    world: ops._World, library: ops._Library, maps: dict[str, TurnMap]
) -> None:
    """Fails when a worker's issue thread is stored as its JSON, or composed without a
    turn for its body, each shown comment and each field change, or with a participant
    keyed by anything but the email it names, or titled other than a native issue is."""
    src = world.assign()
    _open(world)
    claim = ops._claim()
    assert issue_thread.PUT_FEATURE in claim.server_features
    answer = ops._put(claim.claim, _thread())
    uri = assigned_uri(src.source_id, "page-1")
    assert (answer.status, answer.source_uri) == ("stored", uri)
    row = library.docs[uri]
    assert row["title"] == "ENG-7 Export fails on large tables"
    content = row["content"]
    assert "The nightly export stops at 2 GB." in content and '"events"' not in content
    assert "triage-bot commented at 2026-02-01T10:00:00Z:" in content
    assert "History" in content and "Ana Ruiz changed status at" in content
    assert "x" not in content.split("History")[0].split("storage alert.")[1]  # hidden
    metadata = json.loads(row["metadata"])
    assert metadata["source_item_type"] == "issue_thread"
    assert metadata["ingested_format"] == "issue_thread"
    assert metadata["source_author"] == "Ana Ruiz"
    turn_map = maps[uri]
    assert (turn_map.kind, turn_map.item_type) == ("chat", "issue_thread")
    assert [t.speaker for t in turn_map.turns] == [
        "Ana Ruiz",
        "triage-bot",
        "Ana Ruiz",
        "triage-bot",
    ]
    people = {p.name: p for p in turn_map.participants}
    assert people["Ana Ruiz"].email == "ana.ruiz@example.com"
    assert people["Ana Ruiz"].store_id == "" and people["triage-bot"].non_human
    # The same record again is the copy it is.
    writes = library.writes
    assert ops._put(claim.claim, _thread()).status == "unchanged"
    assert library.writes == writes


def _table_text(monkeypatch: pytest.MonkeyPatch) -> str:
    """The record a table reader builds of a row whose columns hold RECORD, its changes
    column holding one more change, of a field the profile does not send."""
    monkeypatch.syspath_prepend(str(_WORKER))
    table = importlib.import_module("loom_source_worker.readers.table")
    unsent = {
        "field": "priority",
        "from": "",
        "to": "High",
        "actor": BOT,
        "at": "2026-02-03T00:00:00Z",
    }
    row = {
        "thread_number": RECORD["number"],
        "thread_state": RECORD["state"],
        "thread_labels": RECORD["labels"],
        "thread_author_email": ANA["email"],
        "thread_comments": json.dumps(RECORD["comments"]),
        "thread_events": json.dumps([*RECORD["events"], unsent]),
    }
    return table._thread_record(
        row,
        table._ThreadColumns(shape="issue_thread"),
        RECORD["title"],
        RECORD["body"],
        RECORD["url"],
        ANA["name"],
        RECORD["opened_at"],
    )


def test_the_record_a_table_row_holds_composes_the_copy_the_same_record_does(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a table reader's record of a row with a changes column composes another
    text, other turns or other metadata than the same thread sent as a record by hand,
    or sends a change of a field its profile does not name."""
    src = world.assign()
    _open(world)
    claim = ops._claim().claim
    from_table = _table_text(monkeypatch)
    assert '"priority"' not in from_table
    by_hand = json.dumps(RECORD, indent=2, sort_keys=False)  # another spelling
    assert ops._put(claim, _thread(from_table)).status == "stored"
    assert ops._put(claim, _thread(by_hand, "page-2")).status == "stored"
    rows = [library.docs[assigned_uri(src.source_id, d)] for d in ("page-1", "page-2")]
    assert rows[0]["content"] == rows[1]["content"]

    def own(row: dict[str, Any]) -> dict[str, Any]:
        metadata = json.loads(row["metadata"])
        return {k: v for k, v in metadata.items() if "page-" not in json.dumps(v)}

    assert own(rows[0]) == own(rows[1])
    turns = [maps[assigned_uri(src.source_id, d)].turns for d in ("page-1", "page-2")]
    assert turns[0] == turns[1] and len(turns[0]) == 4


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"title": None}, "title"),
        ({"opened_at": "2026-02-01T09:00:00"}, "opened_at"),
        ({"url": "ftp://tracker.example.com/ENG-7"}, "url"),
        ({"comments": [{"created_at": "2026-02-01T10:00:00Z", "body": 1}]}, "comments.0.body"),
        (
            {"events": [{"field": "status", "at": "2026-02-02T08:00:00Z", "by": "Ana"}]},
            "events.0.by",
        ),
        (
            {"comments": [{"created_at": "2026-02-01T10:00:00Z", "url": "http://a.example.com"}]},
            "comments.0.url",
        ),
    ],
)
def test_a_record_the_format_refuses_answers_invalid_format_and_writes_nothing(
    world: ops._World, library: ops._Library, change: dict[str, Any], reason: str
) -> None:
    """Fails when a record the format refuses is written, or answered without the path of
    the field it breaks, or with a value of it."""
    world.assign()
    _open(world)
    claim = ops._claim().claim
    record = {k: v for k, v in {**RECORD, **change}.items() if v is not None}
    answer = ops._put(claim, _thread(record))
    assert (answer.status, answer.reason, library.writes) == ("invalid_format", reason, 0)
    assert ops._put(claim, _thread("[1, 2]")).reason == "record"


def test_a_record_before_every_process_composes_one_is_refused_and_writes_nothing(
    world: ops._World, lane: ops._Library
) -> None:
    """Fails when a claim names the word before every live process composes a record, or
    when a put or a batch entry of one is taken then: an older process refuses the record
    as invalid input, and the worker would count its document failed."""
    world.assign()
    claim = ops._claim()
    assert issue_thread.PUT_FEATURE not in claim.server_features
    with pytest.raises(OverloadedError) as refused:
        ops._put(claim.claim, _thread())
    assert refused.value.to_detail()["reason"] == "rollout_incomplete"
    answer = batches._batch(claim.claim, batches._entry("page-2"), _thread())
    assert [(r.status, r.error_code) for r in answer.results] == [
        ("stored", ""),
        ("failed", OverloadedError.code),
    ]
    assert list(lane.docs) == [assigned_uri(world.rows["notes"].source_id, "page-2")]


def test_a_batch_writes_a_thread_alone_in_its_place(
    world: ops._World, lane: ops._Library, maps: dict[str, TurnMap]
) -> None:
    """Fails when a batch drops a thread's turn map, writes the entries after a thread
    before it, or ends at a record the format refuses instead of answering it alone."""
    src = world.assign()
    _open(world)
    claim = ops._claim().claim
    answer = batches._batch(
        claim,
        batches._entry("page-1"),
        _thread(document_id="page-2"),
        _thread({**RECORD, "url": "mailto:ana"}, document_id="page-3"),
        batches._entry("page-4"),
    )
    assert [(r.status, r.reason) for r in answer.results] == [
        ("stored", ""),
        ("stored", ""),
        ("invalid_format", "url"),
        ("stored", ""),
    ]
    thread = assigned_uri(src.source_id, "page-2")
    assert set(maps) == {thread} and len(maps[thread].turns) == 4
    assert lane.docs[thread]["title"] == "ENG-7 Export fails on large tables"


def test_a_batch_s_thread_is_audited_under_the_batch_in_a_row_of_its_own(
    world: ops._World, lane: ops._Library, maps: dict[str, TurnMap]
) -> None:
    """Fails when a thread a batch writes is audited as a `put`, a call the worker never
    made, or leaves no row of its own beside the bulk write's, or names its address
    other than by its hash."""
    src = world.assign()
    _open(world)
    claim = ops._claim().claim
    answer = batches._batch(claim, batches._entry("page-1"), _thread(document_id="page-2"))
    assert [r.status for r in answer.results] == ["stored", "stored"]
    thread = assigned_uri(src.source_id, "page-2")
    (event, bulk), (thread_event, own) = [(a["event_type"], a["subject"]) for a in lane.audits]
    assert (event, thread_event) == (batches.PUT_BATCH, batches.PUT_BATCH)
    assert bulk["stored"] == 1 and own["source_id"] == src.source_id
    assert own["address_sha256"] == address_sha256(thread)
    assert thread not in json.dumps(lane.audits, default=str)


def test_a_record_with_no_number_or_title_is_titled_by_its_document_id(
    world: ops._World, library: ops._Library, maps: dict[str, TurnMap]
) -> None:
    """Fails when a record whose number and title are both empty, which the format takes,
    gives an untitled copy: every other copy a worker writes is titled by its id at
    least."""
    src = world.assign()
    _open(world)
    answer = ops._put(ops._claim().claim, _thread({**RECORD, "number": "", "title": ""}))
    assert answer.status == "stored"
    assert library.docs[assigned_uri(src.source_id, "page-1")]["title"] == "page-1"


def test_a_mirrored_source_writes_the_thread_into_the_mirror_with_its_list(
    world: ops._World, library: ops._Library, maps: dict[str, TurnMap], mirror: Any
) -> None:
    """Fails when a mirrored source's issue thread lands outside the namespace's mirror or
    without the list its put carried."""
    src = mirrored._mirrored(world)
    _open(world)
    claim = ops._claim().claim
    answer = ops._put(claim, _thread(access=mirrored._list()))
    uri = assigned_uri(src.source_id, "page-1") + mirror_uri_suffix(src.source_id)
    assert (answer.status, answer.source_uri) == ("stored", uri)
    row = library.docs[uri]
    assert row["namespace"] == mirrored.MIRROR
    assert access_list.from_json(row["access_json"]).emails == ("ann@example.com",)
    assert uri in maps


def test_a_mirrored_source_s_thread_in_a_batch_lands_in_the_mirror_with_its_list(
    world: ops._World, lane: ops._Library, maps: dict[str, TurnMap], mirror: Any
) -> None:
    """Fails when a mirrored source's issue thread sent in a batch lands outside the
    mirror the batch's first list made, or without its own list or turn map."""
    src = mirrored._mirrored(world)
    _open(world)
    claim = ops._claim().claim
    bob = mirrored._list(emails=["bob@example.com"])
    answer = batches._batch(
        claim,
        batches._entry("page-1", access=mirrored._list()),
        _thread(document_id="page-2", access=bob),
    )
    suffix = mirror_uri_suffix(src.source_id)
    uris = [assigned_uri(src.source_id, f"page-{n}") + suffix for n in (1, 2)]
    assert [(r.status, r.source_uri) for r in answer.results] == [
        ("stored", uris[0]),
        ("stored", uris[1]),
    ]
    row = lane.docs[uris[1]]
    assert row["namespace"] == mirrored.MIRROR
    assert access_list.from_json(row["access_json"]).emails == ("bob@example.com",)
    assert set(maps) == {uris[1]} and mirror.made == 1


def test_a_thread_the_exclusion_list_names_is_unchanged_and_never_composed(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a put or a batch entry of a thread the source's exclusion list names is
    composed (a record the format refuses would answer `invalid_format`) or written."""
    src = world.assign()
    _open(world)
    claim = ops._claim().claim
    names = frozenset(assigned_uri(src.source_id, d) for d in ("page-1", "page-2"))

    async def excluded_addresses(turn: Any) -> frozenset[str]:
        return names

    monkeypatch.setattr(turns, "excluded_addresses", excluded_addresses)
    uri = assigned_uri(src.source_id, "page-1")
    answer = ops._put(claim, _thread("[1, 2]"))
    assert (answer.status, answer.source_uri) == ("unchanged", uri)
    batch = batches._batch(claim, _thread("[1, 2]", "page-2"), batches._entry("page-3"))
    assert [r.status for r in batch.results] == ["unchanged", "stored"]
    assert lane.copies(src.source_id) == [assigned_uri(src.source_id, "page-3")]


def test_a_batch_thread_a_keep_out_holds_is_unchanged_and_its_copy_retired(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a batch stores a thread whose composed text names the person at an
    address an erasure erased whole, keeps the source's copy there, or stops the batch."""
    src = world.assign()
    _open(world)
    uri = lane.seed(src.source_id, "page-1")
    kept._erased(monkeypatch, (kept._worker_entry(src, "page-1"),))
    claim = ops._claim().claim
    named = {**RECORD, "body": "Questions go to ana@acme.com"}
    answer = batches._batch(claim, _thread(named, revision="r2"), batches._entry("page-2"))
    assert [(r.status, r.source_uri) for r in answer.results] == [
        ("unchanged", uri),
        ("stored", assigned_uri(src.source_id, "page-2")),
    ]
    assert lane.copies(src.source_id) == [assigned_uri(src.source_id, "page-2")]
    assert maps == {}


def test_a_thread_after_the_entry_that_ended_the_batch_is_not_attempted(
    world: ops._World, lane: ops._Library, maps: dict[str, TurnMap]
) -> None:
    """Fails when a thread after an entry that ended the batch is written, or answered
    other than `not_attempted`."""
    src = world.assign()
    _open(world)
    claim = ops._claim().claim
    taken = assigned_uri(src.source_id, "page-2")
    lane.docs[taken] = dict(
        documents_repo.build_document_row(
            prior=None,
            org=ops.ORG,
            namespace=ops.HOME,
            source_uri=taken,
            content="A member's own.",
            actor="human:wes",
            version=1,
        )
    )
    answer = batches._batch(
        claim, batches._entry("page-1"), batches._entry("page-2"), _thread(document_id="page-3")
    )
    assert [(r.status, r.error_code) for r in answer.results] == [
        ("stored", ""),
        ("failed", "SOURCE_ADDRESS_TAKEN"),
        ("not_attempted", ""),
    ]
    assert lane.copies(src.source_id) == [assigned_uri(src.source_id, "page-1")]
    assert maps == {}


@pytest.mark.suite_gate
@pytest.mark.parametrize(
    ("refusal", "code"), [("address", "SOURCE_ADDRESS_TAKEN"), ("suite", "CHECKS_REQUIRED")]
)
def test_a_thread_its_own_write_refuses_is_answered_past_in_a_turn_that_lists_the_word(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    suite: Any,
    refusal: str,
    code: str,
) -> None:
    """Fails when a batch of a turn whose claim listed `batch_past_refusals` ends at a
    thread its own write refuses for its own document (another writer holds its address,
    or a required suite holds it), answers that thread otherwise than its put is refused,
    writes it, or leaves the entry after it unwritten."""
    src = world.assign()
    _open(world)
    entries = [batches._entry("page-1"), _thread(document_id="page-2"), batches._entry("page-3")]
    suite.passed = {ops._sha(entries[0]), ops._sha(entries[2])}
    if refusal == "address":
        taken = assigned_uri(src.source_id, "page-2")
        lane.docs[taken] = dict(
            documents_repo.build_document_row(
                prior=None,
                org=ops.ORG,
                namespace=ops.HOME,
                source_uri=taken,
                content="A member's own.",
                actor="human:wes",
                version=1,
            )
        )
    claim = ops._claim(features=[turns.PAST_REFUSALS_FEATURE]).claim
    answer = batches._batch(claim, *entries)
    assert [(r.status, r.error_code) for r in answer.results] == [
        ("stored", ""),
        ("failed", code),
        ("stored", ""),
    ]
    assert lane.copies(src.source_id) == [
        assigned_uri(src.source_id, "page-1"),
        assigned_uri(src.source_id, "page-3"),
    ]
    assert maps == {}


def test_a_batch_s_threads_fetch_their_pages_under_its_one_unfurl_deadline(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    pages: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a batch's thread fetches the pages its text links to outside the
    batch's unfurl deadline, so slow hosts would hold the call past the worker's wait, or
    when the thread whose timeout does not fit before it is not answered not_attempted
    with every later entry, or is not written once a batch sends it first."""
    src = world.assign()
    _open(world)
    cfg = UnfurlConfig(hosts=frozenset({unfurls.HOST}), per_item=3, timeout_s=5, max_chars=999)
    monkeypatch.setattr(unfurl_app, "config_for", lambda _raw, *, where: cfg)
    monkeypatch.setattr(unfurl_app, "BATCH_UNFURL_S", 10)
    clock = ManualClock()
    monkeypatch.setattr(unfurl_app, "monotonic", clock.monotonic)
    monkeypatch.setattr(ingest_lane, "monotonic", clock.monotonic)

    async def slow(url: str, _cfg: UnfurlConfig, _timeout: float) -> unfurl_app.FetchOutcome:
        pages["asked"].append(url)
        clock.advance(3)  # a healthy host, answering in time
        return unfurl_app.Page(unfurls.AT, unfurls.PAGE.encode(), "text", "utf-8")

    monkeypatch.setattr(unfurl_app, "_fetch", slow)
    claim = ops._claim().claim
    linked = {**RECORD, "body": f"The steps live at {unfurls.PAGE_URL}."}
    threads = [_thread(linked, f"page-{n}") for n in (1, 2, 3)]
    answer = batches._batch(claim, *threads, batches._entry("page-4"))
    # The first thread's fetch starts the 10 s at 0 s and the second's at 3 s; the third's,
    # at 6 s, would end past them.
    assert batches._statuses(answer) == ["stored", "stored", "not_attempted", "not_attempted"]
    assert pages["asked"] == [unfurls.PAGE_URL] * 2
    for d in ("page-1", "page-2"):
        assert unfurls.PAGE in lane.docs[assigned_uri(src.source_id, d)]["content"]
    again = batches._batch(claim, threads[2], batches._entry("page-4"))
    assert batches._statuses(again) == ["stored", "stored"]
    assert unfurls.PAGE in lane.docs[assigned_uri(src.source_id, "page-3")]["content"]


def test_a_batch_s_unfurl_deadline_starts_at_its_first_fetch(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    pages: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread with nothing to fetch starts the batch's unfurl deadline, so the
    first thread that fetches, written after slow writes of threads that link none, is
    answered not_attempted: its record, already composed, is composed again when the batch
    is sent again."""
    src = world.assign()
    _open(world)
    cfg = UnfurlConfig(hosts=frozenset({unfurls.HOST}), per_item=3, timeout_s=5, max_chars=999)
    monkeypatch.setattr(unfurl_app, "config_for", lambda _raw, *, where: cfg)
    monkeypatch.setattr(unfurl_app, "BATCH_UNFURL_S", 10)
    clock = ManualClock()
    monkeypatch.setattr(unfurl_app, "monotonic", clock.monotonic)
    monkeypatch.setattr(ingest_lane, "monotonic", clock.monotonic)
    write = worker_threads.write

    async def slow(*args: Any, **kw: Any) -> worker_threads.Answer:
        answer = await write(*args, **kw)
        clock.advance(8)  # the thread's screen, embedding and turn map write
        return answer

    monkeypatch.setattr(worker_threads, "write", slow)
    linked = {**RECORD, "body": f"The steps live at {unfurls.PAGE_URL}."}
    answer = batches._batch(ops._claim().claim, _thread(), _thread(linked, "page-2"))
    # The second thread's fetch starts the 10 s at 8 s; from the first thread's unfurl,
    # which fetches nothing, 2 s would be left of its 5.
    assert batches._statuses(answer) == ["stored", "stored"]
    assert pages["asked"] == [unfurls.PAGE_URL]
    assert unfurls.PAGE in lane.docs[assigned_uri(src.source_id, "page-2")]["content"]


def test_the_put_s_media_type_pattern_is_the_records_and_a_json_schema_pattern() -> None:
    """Fails when the put's `mime_type` pattern takes another type than the records', such
    as one an unescaped `.` or `+` lets through, or holds an escape a JSON Schema reader's
    unicode pattern refuses (`\\-`)."""
    schema = KnowledgeSourceWorkerPutInput.model_json_schema()
    pattern = schema["properties"]["mime_type"]["pattern"]
    for media_type in (issue_thread.MEDIA_TYPE, email_thread.MEDIA_TYPE):
        assert re.fullmatch(pattern, media_type)
        for near in (media_type.replace("vnd.", "vndx"), media_type.replace("+", "")):
            assert not re.fullmatch(pattern, near)
    assert "\\-" not in pattern


def test_a_batch_s_thread_with_its_text_at_a_new_revision_rewrites_its_row_under_the_batch(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a batch's thread whose composed text did not change at a new revision
    is written whole, or its row's effects name a put, a call the worker never made."""
    world.assign()
    _open(world)
    claim = ops._claim().claim
    assert batches._statuses(batches._batch(claim, _thread())) == ["stored"]
    routes: list[str] = []
    after_publish = turns.document_effects.after_publish

    async def recorded(ctx: Any) -> None:
        routes.append(ctx.route)
        await after_publish(ctx)

    monkeypatch.setattr(turns.document_effects, "after_publish", recorded)
    writes = lane.writes
    assert batches._statuses(batches._batch(claim, _thread(revision="r2"))) == ["unchanged"]
    assert (routes, lane.writes) == ([batches.PUT_BATCH], writes + 1)  # the row alone


def test_a_thread_holds_its_call_to_the_op_s_issue_thread_budget(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a put or a batch that writes a thread is held to a budget that does not
    price its composing and turn map, or a batch's to one past the worker's wait."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        worker_threads, "note_costlier_budget_shape", lambda op, shape: noted.append((op, shape))
    )
    world.assign()
    _open(world)
    claim = ops._claim().claim
    assert ops._put(claim, _thread()).status == "stored"
    assert batches._statuses(batches._batch(claim, _thread(document_id="page-2"))) == ["stored"]
    shape = worker_threads.ISSUE_THREAD_SHAPE
    assert noted == [(turns.WORKER_PUT, shape), (turns.WORKER_PUT_BATCH, shape)]
    put, batch = (OP_SHAPE_BUDGETS_P99_MS[op] for op in (turns.WORKER_PUT, batches.PUT_BATCH))
    assert put[shape] == put["transcript"]
    assert (
        batch["unfurl"] < batch[shape] < knowledge_source_worker_put_batch.client_timeout_s * 1000
    )


def test_a_batch_carries_at_most_its_bound_of_threads() -> None:
    """Fails when a put_batch with more issue threads than the op's bound is taken: each
    is written alone, at a put's cost, and the call waits for them all."""
    entries = [_thread(document_id=f"page-{n}") for n in range(THREAD_ENTRIES_MAX + 1)]
    with pytest.raises(pydantic.ValidationError) as refused:
        KnowledgeSourceWorkerPutBatchInput(**batches._body("claim", *entries))
    assert f"at most {THREAD_ENTRIES_MAX} threads" in str(refused.value)
    KnowledgeSourceWorkerPutBatchInput(**batches._body("claim", *entries[1:]))


def test_a_put_of_a_record_counts_the_links_and_facets_its_copy_left_out(
    world: ops._World, library: ops._Library, maps: dict[str, TurnMap]
) -> None:
    """Fails when a thread's put answers other counts of its declared links than a text
    put of the same links does."""
    world.assign()
    _open(world)
    claim = ops._claim().claim
    links = [{"relation": "cites", "target": "https://acme.example.com/a"}, {"relation": " "}]
    answer = ops._put(claim, _thread(links=links))
    assert (answer.status, answer.links_invalid) == ("stored", 1)
    with pytest.raises(LoomServerError):
        ops._put(claim, _thread(text_sha256="0" * 64))
