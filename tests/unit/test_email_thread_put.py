"""An email thread a mapped or table reader, or a push, sends as one record
(`application/vnd.loom.email-thread+json`) by put or in a put_batch: refused before it is
composed unless the source's guard admits its mailbox, else composed on the server by the
mail composer, a turn per message, and written as one document per part, each later part
continuing the one before it. The registry, the lease table and the documents are the
worker ops' in memory."""

from __future__ import annotations

import hashlib
import importlib
import json
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pydantic
import pytest
from loom import push_session

from server.core import ch_params, label_scope
from server.core.ch import sequential_reads_active
from server.core.errors import OverloadedError
from server.identity.domain import relations
from server.insights.app import audit as audit_app
from server.knowledge.api.models_source_worker import (
    THREAD_ENTRIES_MAX,
    KnowledgeSourceWorkerPutBatchInput,
)
from server.knowledge.api.ops_source_worker import knowledge_source_worker_put_batch
from server.knowledge.app import discussion_writes, mail_access, mail_guard, worker_mail
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import unfurl as unfurl_app
from server.knowledge.app.item_links_write import normalised
from server.knowledge.app.removal_audit import address_hmac
from server.knowledge.domain import email_thread, issue_thread
from server.knowledge.domain import mail_guard as rules
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.kinds import mail
from server.knowledge.domain.mail_guard import Attestation, Facts, MailConfig
from server.knowledge.domain.source_links import document_addresses
from server.knowledge.domain.thread_records import RecordInvalid
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import documents as documents_repo
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.unit import test_absent_share_guard as guard
from tests.unit import test_source_exclusions as exclusions
from tests.unit import test_source_worker_ops as ops
from tests.unit import test_source_worker_put_batch as batches
from tests.unit.test_source_exclusions import copies as copies  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture
from tests.unit.test_source_worker_put_batch import lane as lane  # the fixture

_WORKER = Path(__file__).resolve().parents[2] / "source_worker"

HELP, SALES, ANA_BOX = "help@example.com", "sales@example.com", "ana.ruiz@example.com"
ANA = {"name": "Ana Ruiz", "email": "Ana.Ruiz@Example.com"}
BEN = {"name": "Ben Ode", "email": "ben@example.com"}
DESK = {"name": "Help desk", "email": HELP}


def _message(n: int, sender: dict[str, str], body: str, **fields: Any) -> dict[str, Any]:
    return {
        "message_id": f"<m{n}@example.com>",
        "subject": "Launch plan",
        "sender": sender,
        "to": [DESK],
        "sent_at": f"2026-02-01T09:{n:02d}:00+00:00",
        "url": f"https://mail.example.com/m/{n}",
        "body_text": body,
        "content_type": "text/plain",
        **fields,
    }


# One thread: a question, a reply quoting it, and an automatic answer, whose header marks
# it, beside a header no composer reads.
RECORD: dict[str, Any] = {
    "mailbox": "Help@Example.com",
    "conversation_id": "conv-1",
    "messages": [
        _message(0, ANA, "Shall we launch on Monday?", headers={"X-Tracking": "trk-5521"}),
        _message(
            1,
            BEN,
            "Monday works.\n\nOn Sun, Feb 1, 2026 Ana Ruiz wrote:\n> Shall we launch on Monday?",
            in_reply_to="<m0@example.com>",
            references=["<m0@example.com>"],
            subject="Re: Launch plan",
            cc=[ANA],
            attachments=[{"name": "plan.pdf", "bytes": 2048}],
        ),
        _message(
            2,
            DESK,
            "We received your message.",
            headers={"Auto-Submitted": "auto-replied"},
            in_reply_to="<m1@example.com>",
        ),
    ],
}


def _thread(record: Any = None, document_id: str = "conv-1", **fields: Any) -> dict[str, Any]:
    """A put, or a batch entry, of `record` (RECORD by default) as its JSON text."""
    text = record if isinstance(record, str) else json.dumps(RECORD if record is None else record)
    return {
        "document_id": document_id,
        "revision": "r1",
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "title": "",
        "mime_type": email_thread.MEDIA_TYPE,
        "payload": text,
        **fields,
    }


def _long(count: int) -> dict[str, Any]:
    """A thread of `count` messages, Ana and Ben by turns, each a minute after the last."""
    messages = [
        _message(
            n % 60,
            ANA if n % 2 == 0 else BEN,
            f"Point {n} of the plan.",
            message_id=f"<p{n}@example.com>",
            sent_at=f"2026-02-01T{9 + n // 60:02d}:{n % 60:02d}:00Z",
        )
        for n in range(count)
    ]
    return {"mailbox": HELP, "conversation_id": "conv-2", "messages": messages}


class _Mail:
    """The source's mail column, which every read of it answers, the person stores'
    facts each read finds, and each outcome the thread metric counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *boxes: str) -> None:
        self.mail = MailConfig(rules.SHAPE, boxes).as_json() if boxes else ""
        self.persons: set[str] = set()
        self.outcomes: list[str] = []

        async def read_mail(org: str, namespace: str, keys: Any) -> dict[Any, str]:
            return {key: self.mail for key in keys} if self.mail else {}

        async def facts_for(org: str, addresses: Any) -> Facts:
            return Facts(frozenset(self.persons))

        monkeypatch.setattr(catalog_store, "read_mail", read_mail)
        monkeypatch.setattr(mail_guard, "facts_for", facts_for)
        monkeypatch.setattr(
            worker_mail.metrics,
            "record_mail_thread",
            lambda *, outcome: self.outcomes.append(outcome),
        )


@pytest.fixture
def maps(monkeypatch: pytest.MonkeyPatch) -> dict[str, TurnMap]:
    """Each turn map a write stored, by its copy's address."""
    stored: dict[str, TurnMap] = {}

    async def record_turn_map(row: Any, turn_map: Any) -> None:
        stored[row["source_uri"]] = turn_map

    monkeypatch.setattr(discussion_writes, "record_turn_map", record_turn_map)
    return stored


@pytest.fixture(autouse=True)
def inside(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org verified example.com, so every sender of these threads is inside it and
    each message keeps its body."""

    async def inside_domains(org: str) -> frozenset[str]:
        return frozenset({"example.com"})

    monkeypatch.setattr(mail_access, "inside_domains", inside_domains)


@pytest.fixture
def heads(library: ops._Library, monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    """The heads of the copies, read from the library as the statement reads them, and
    the deleted heads a case puts in the dict answered, which the library no longer
    holds."""
    deleted: dict[str, dict[str, Any]] = {}

    async def head_facts(org: str, namespace: str, uris: Any) -> dict[str, dict[str, Any]]:
        live = {uri: library.docs[uri] for uri in uris if uri in library.docs}
        gone = {
            uri: {**deleted[uri], "superseded_at": "2026-02-02T00:00:00+00:00"}
            for uri in uris
            if uri in deleted
        }
        return gone | live

    monkeypatch.setattr(documents_repo, "head_facts", head_facts)
    return deleted


def _open(world: ops._World) -> None:
    """Every live process reads mail sources and composes email threads."""
    world.fleet.update({rules.MAIL_SOURCES_MIGRATION, email_thread.EMAIL_THREAD_SHAPE_MIGRATION})


def _admitted(world: ops._World, *boxes: str) -> str:
    """A claim of a turn after one whose last commit reported `boxes` as shared mailboxes
    read by a credential scoped to them: the guard admits each."""
    evidence = [{"address": b, "type": "shared", "credential_scope": "mailboxes"} for b in boxes]
    ops._done(ops._claim().claim, mailbox_evidence=evidence)
    world.now += timedelta(days=1)
    return ops._claim().claim


def test_a_thread_is_composed_a_turn_per_message_with_its_quotes_and_automated_mail_left_out(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a worker's email thread is stored as its JSON, keeps a reply's quote of
    the message before it or an automatic answer, keeps a header the composer does not
    read, or is titled other than by its subject, `(no subject)` for none."""
    src = world.assign()
    box = _Mail(monkeypatch, HELP)
    _open(world)
    claim = _admitted(world, HELP)
    answer = ops._put(claim, _thread())
    uri = assigned_uri(src.source_id, "conv-1")
    assert (answer.status, answer.source_uri) == ("stored", uri)
    row = library.docs[uri]
    assert row["title"] == "Launch plan"
    content = row["content"]
    assert "Shall we launch on Monday?" in content and "Monday works." in content
    assert content.count("Shall we launch on Monday?") == 1  # the quote stripped
    assert "We received your message." not in content
    assert "trk-5521" not in content + row["metadata"] and '"messages"' not in content
    metadata = json.loads(row["metadata"])
    assert metadata["source_item_type"] == metadata["ingested_format"] == "email_thread"
    assert (metadata["mailbox"], metadata["part"], metadata["parts"]) == (HELP, 0, 1)
    assert metadata["stripped_quotes"] >= 1 and metadata["automated_left_out"] == 1
    assert metadata["source_author"] == "Ana Ruiz"
    turn_map = maps[uri]
    assert (turn_map.kind, turn_map.item_type) == ("chat", "email_thread")
    assert [t.speaker for t in turn_map.turns] == ["Ana Ruiz", "Ben Ode"]
    assert {p.email for p in turn_map.participants} == {ANA_BOX, BEN["email"], HELP}
    # The same record again is the copy it is.
    writes = library.writes
    assert ops._put(claim, _thread()).status == "unchanged"
    assert library.writes == writes
    assert box.outcomes == ["stored", "unchanged"]
    # A thread with no subject is titled as a mail source's is: no copy is untitled.
    bare = {**RECORD, "messages": [{**m, "subject": ""} for m in RECORD["messages"]]}
    assert ops._put(claim, _thread(bare, "conv-2")).status == "stored"
    assert library.docs[assigned_uri(src.source_id, "conv-2")]["title"] == "(no subject)"


def _worker(monkeypatch: pytest.MonkeyPatch, name: str) -> ModuleType:
    monkeypatch.syspath_prepend(str(_WORKER))
    return importlib.import_module(f"loom_source_worker.{name}")


def _mapped_text(monkeypatch: pytest.MonkeyPatch) -> str:
    """The record a mapped reader builds of RECORD as an upstream answers it: its own
    keys, a list of headers and a time with its offset."""
    mapping = _worker(monkeypatch, "mapping")
    read = _worker(monkeypatch, "mapping_read")
    sent = _worker(monkeypatch, "email_thread")
    block = mapping.EmailThread.model_validate_json(
        json.dumps(
            {
                "shape": "email_thread",
                "mailbox_path": "$.box",
                "conversation_id_path": "$.id",
                "messages": {
                    "items_path": "$.items[*]",
                    "message_id_path": "$.mid",
                    "in_reply_to_path": "$.parent",
                    "references_path": "$.refs[*]",
                    "subject_path": "$.subject",
                    "sender": {"name_path": "$.from.name", "email_path": "$.from.address"},
                    "to": {
                        "items_path": "$.to[*]",
                        "name_path": "$.name",
                        "email_path": "$.address",
                    },
                    "cc": {
                        "items_path": "$.cc[*]",
                        "name_path": "$.name",
                        "email_path": "$.address",
                    },
                    "sent_path": "$.at",
                    "url_path": "$.link",
                    "body_path": "$.text",
                    "headers_path": "$.headers",
                    "content_type_path": "$.type",
                    "attachments": {
                        "items_path": "$.files[*]",
                        "name_path": "$.file",
                        "bytes_path": "$.size",
                    },
                },
            }
        )
    )

    def people(found: list[dict[str, str]]) -> list[dict[str, str]]:
        return [{"name": p["name"], "address": p["email"]} for p in found]

    upstream = {
        "id": RECORD["conversation_id"],
        "box": RECORD["mailbox"],
        "items": [
            {
                "mid": m["message_id"],
                "parent": m.get("in_reply_to"),
                "refs": m.get("references", []),
                "subject": m["subject"],
                "from": people([m["sender"]])[0],
                "to": people(m["to"]),
                "cc": people(m.get("cc", [])),
                "at": m["sent_at"].replace("+00:00", "+01:00").replace("T09", "T10"),
                "link": m["url"],
                "text": m["body_text"],
                "headers": [{"name": k, "value": v} for k, v in m.get("headers", {}).items()],
                "type": m["content_type"],
                "files": [
                    {"file": a["name"], "size": a["bytes"]} for a in m.get("attachments", [])
                ],
            }
            for m in RECORD["messages"]
        ],
    }
    record = read.email_thread_record(upstream, block, "iso8601", link=lambda url: url)
    assert record["mailbox"] == HELP
    assert record["messages"][0]["headers"] == {}  # a header no composer reads stays
    return sent.text_of(record)


def _table_text(monkeypatch: pytest.MonkeyPatch) -> str:
    """The record a table reader builds of a row whose body column holds RECORD's
    messages."""
    table = _worker(monkeypatch, "readers.table")
    row = {"thread_mailbox": RECORD["mailbox"], "thread_conversation_id": "conv-1"}
    text, mailbox = table._email_thread_record(row, json.dumps(RECORD["messages"]))
    assert mailbox == HELP and "trk-5521" not in text
    return text


def test_a_mapped_walk_a_table_row_and_a_push_of_one_thread_compose_the_same_copy(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the record a mapped reader or a table reader builds of a thread, or the
    one a push session sends, composes another text, other turns or other metadata than
    the others."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    claim = _admitted(world, HELP)
    pushed, media_type = push_session._text({"shape": "email_thread", "thread": RECORD})
    assert media_type == email_thread.MEDIA_TYPE
    texts = {
        "mapped": _mapped_text(monkeypatch),
        "table": _table_text(monkeypatch),
        "push": pushed,
    }
    for document_id, text in texts.items():
        assert ops._put(claim, _thread(text, document_id)).status == "stored"
    rows = [library.docs[assigned_uri(src.source_id, d)] for d in texts]
    assert {row["content"] for row in rows} == {rows[0]["content"]}
    assert {row["title"] for row in rows} == {"Launch plan"}

    def own(row: dict[str, Any]) -> dict[str, Any]:
        metadata = json.loads(row["metadata"])
        assert metadata["stripped_quotes"] >= 1
        return {k: v for k, v in metadata.items() if not str(v).startswith(tuple(texts))}

    assert own(rows[0]) == own(rows[1]) == own(rows[2])
    turns = [maps[assigned_uri(src.source_id, d)].turns for d in texts]
    assert turns[0] == turns[1] == turns[2] and len(turns[0]) == 2


def test_a_thread_past_the_message_bound_is_written_in_parts_each_continuing_the_last(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a long thread is cut, its later parts are written at addresses a thread
    sent again does not write again, a part declares no `continues` link to the one before
    it, a thread sent again shorter keeps the parts past its new end, or a first part
    reported gone leaves its later parts served."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(23), "conv-2")).status == "stored"
    uris = [assigned_uri(src.source_id, email_thread.part_id("conv-2", n)) for n in range(3)]
    assert library.copies(src.source_id) == sorted(uris)
    first, second, third = (json.loads(library.docs[u]["metadata"]) for u in uris)
    assert (first["parts"], second["part"], third["part"]) == (3, 1, 2)
    assert {m["source_document_id"] for m in (first, second, third)} == {"conv-2"}
    assert second["entry_links"] == [
        {"relation": email_thread.CONTINUES, "target": uris[0], "attributes": {}}
    ]
    assert third["entry_links"][0]["target"] == uris[1] and "entry_links" not in first
    # Every namespace's registry takes the link between two parts.
    link = normalised(relations._seed_index(), email_thread.CONTINUES, uris[1], uris[0])
    assert not isinstance(link, relations.Refusal)
    assert library.docs[uris[1]]["title"] == "Launch plan (part 2)"
    assert [len(maps[u].turns) for u in uris] == [10, 10, 3]
    # Sent again in two parts, the third is retired.
    assert ops._put(claim, _thread(_long(15), "conv-2", revision="r2")).status == "stored"
    assert library.copies(src.source_id) == sorted(uris[:2])
    assert json.loads(library.docs[uris[0]]["metadata"])["parts"] == 2
    # The first part reported gone takes the second with it.
    ops._done(claim, observations=[{"document_id": "conv-2", "kind": "gone"}])
    assert library.copies(src.source_id) == []


def test_a_later_part_names_neither_the_first_author_nor_the_mailbox_unless_it_holds_them(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a later part of a thread is attributed to, dated by or tagged with the
    sender of the first part's first message, or holds the mailbox, while its turn map
    names neither: a person erasure finds a copy by its turn map alone, so their name or
    address would stay on that part."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    # Ana asks the help desk; Ben and Cy answer by turns, to a list alone.
    team = {"name": "Launch team", "email": "launch@example.com"}
    cy = {"name": "Cy Park", "email": "cy@example.com"}
    messages = [_message(0, ANA, "Shall we launch on Monday?")] + [
        _message(n, cy if n % 2 == 0 else BEN, f"Point {n} of the plan.", to=[team])
        for n in range(1, 25)
    ]
    record = {"mailbox": HELP, "conversation_id": "conv-3", "messages": messages}
    put = _thread(record, "conv-3", tags=["author:Ana Ruiz"])
    assert ops._put(claim, put).status == "stored"
    uris = _parts(src, "conv-3", 3)
    first, *later = (json.loads(library.docs[u]["metadata"]) for u in uris)
    assert (first["source_author"], first["mailbox"]) == ("Ana Ruiz", HELP)
    assert "author:Ana Ruiz" in library.docs[uris[0]]["tags"]
    assert [(m["source_author"], m["source_created_at"]) for m in later] == [
        ("Cy Park", "2026-02-01T09:10:00+00:00"),
        ("Cy Park", "2026-02-01T09:20:00+00:00"),
    ]
    for uri, metadata in zip(uris[1:], later, strict=True):
        assert {p.email for p in maps[uri].participants} == {
            BEN["email"],
            cy["email"],
            team["email"],
        }
        assert email_thread.MAILBOX_KEY not in metadata
        held = json.dumps([metadata, library.docs[uri]["tags"]])
        assert not [w for w in ("Ana Ruiz", ANA_BOX, HELP) if w in held], held


@pytest.mark.parametrize(
    ("boxes", "persons", "rule"),
    [
        ((SALES,), set(), rules.MAILBOX_UNNAMED),
        ((), set(), rules.MAILBOX_UNNAMED),  # a source with no mail fields
        ((HELP,), set(), "mailbox_pending"),
        ((HELP,), {HELP}, "person_address"),
    ],
)
def test_a_thread_from_a_mailbox_the_guard_does_not_admit_is_refused_and_writes_nothing(
    world: ops._World,
    lane: ops._Library,
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    boxes: tuple[str, ...],
    persons: set[str],
    rule: str,
) -> None:
    """Fails when a put or a batch entry of a thread from a mailbox the source does not
    name, or one the guard holds pending or refuses, is written, answered without its
    rule, or not counted as refused; or when such an entry ends its batch."""
    world.assign()
    box = _Mail(monkeypatch, *boxes)
    box.persons = persons
    _open(world)
    claim = ops._claim()
    assert email_thread.PUT_FEATURE in claim.server_features
    answer = ops._put(claim.claim, _thread())
    assert (answer.status, answer.reason, answer.source_uri) == ("mailbox_refused", rule, "")
    assert rule in rules.PUT_RULES  # the rules the put's `reason` is described by
    answer = batches._batch(claim.claim, _thread(document_id="conv-3"), batches._entry("page-1"))
    assert [(r.status, r.reason) for r in answer.results] == [
        ("mailbox_refused", rule),
        ("stored", ""),
    ]
    assert list(lane.docs) == [assigned_uri(world.rows["notes"].source_id, "page-1")]
    assert box.outcomes == ["mailbox_refused", "mailbox_refused"]


def test_a_thread_before_every_process_composes_one_is_refused_and_writes_nothing(
    world: ops._World, lane: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a claim names the word before every live process composes an email
    thread, or a put or a batch entry of one is taken then: an older process would store
    the record's JSON as text. The refusal counts no thread on either path."""
    world.assign()
    box = _Mail(monkeypatch, HELP)
    world.fleet.add(rules.MAIL_SOURCES_MIGRATION)
    claim = ops._claim()
    assert email_thread.PUT_FEATURE not in claim.server_features
    with pytest.raises(OverloadedError) as refused:
        ops._put(claim.claim, _thread())
    assert refused.value.to_detail()["reason"] == "rollout_incomplete"
    answer = batches._batch(claim.claim, batches._entry("page-2"), _thread())
    assert [(r.status, r.error_code, r.reason) for r in answer.results] == [
        ("stored", "", ""),
        ("failed", OverloadedError.code, "rollout_incomplete"),
    ]
    assert box.outcomes == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"mailbox": "not an address"}, "mailbox"),
        ({"messages": []}, "messages"),
        ({"messages": [{"message_id": "<m0@example.com>"}]}, "messages.0.sent_at"),
        (
            {"messages": [_message(0, ANA, "x", sent_at="2026-02-01T09:00:00")]},
            "messages.0.sent_at",
        ),
        # Past the years a UTC time holds: composed, it would overflow and answer 500.
        (
            {"messages": [_message(0, ANA, "x", sent_at="0001-01-01T00:00:00+01:00")]},
            "messages.0.sent_at",
        ),
        (
            {"messages": [_message(0, ANA, "x", sent_at="9999-12-31T23:59:59-01:00")]},
            "messages.0.sent_at",
        ),
        ({"thread": "x"}, "thread"),
    ],
)
def test_a_record_the_format_refuses_answers_invalid_format_and_writes_nothing(
    world: ops._World,
    library: ops._Library,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
    reason: str,
) -> None:
    """Fails when a record the format refuses is written, checked against the guard, or
    answered without the path of the field it breaks."""
    world.assign()
    box = _Mail(monkeypatch, HELP)
    _open(world)
    claim = ops._claim().claim
    answer = ops._put(claim, _thread({**RECORD, **change}))
    assert (answer.status, answer.reason, library.writes) == ("invalid_format", reason, 0)
    assert box.outcomes == ["invalid_format"]


_KEYS = {f"k{n}": 1 for n in range(100_000)}
_SENT = {"message_id": "<m0@example.com>", "sent_at": "2026-02-01T09:00:00+00:00"}


@pytest.mark.parametrize(
    ("change", "where"),
    [
        ({"messages": [{}] * 100_000}, "messages.0.message_id"),
        ({"messages": [{**_SENT, **_KEYS}]}, "messages.0"),
        ({"messages": [{**_SENT, "sender": _KEYS}]}, "messages.0.sender"),
        ({"messages": [{**_SENT, "to": [1] * 100_000}]}, "messages.0.to.0"),
        ({"messages": [{**_SENT, "references": [1] * 100_000}]}, "messages.0.references.0"),
        (
            {"messages": [{**_SENT, "attachments": [{"bytes": -1}] * 100_000}]},
            "messages.0.attachments.0.bytes",
        ),
        (_KEYS, "record"),
    ],
)
def test_a_record_of_many_refused_items_or_keys_builds_a_few_errors(
    change: dict[str, Any], where: str
) -> None:
    """Fails when a record of many refused messages, recipients, references,
    attachments or unknown keys builds an error for each: only the first is read, and a
    few KB gzip-inflated to the live bound would build a million on every put."""
    text = json.dumps({**RECORD, **change})
    with pytest.raises(pydantic.ValidationError) as built:
        email_thread.EmailThreadRecord.model_validate_json(text)
    assert built.value.error_count() <= 2
    with pytest.raises(RecordInvalid) as refused:
        email_thread.parse(text)
    assert refused.value.location == where


def test_a_value_the_upstream_holds_past_its_bound_is_cut_and_the_thread_stored(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a value a mail client wrote past the record's bound, such as a
    References header of 201 ids no client trimmed, a list of 501 recipients, a long
    subject or name, an email that is no address or a header the composer does not read,
    refuses the thread, which would then be refused on every send, or when a list keeps
    other items than the composer reads: the newest references, the first recipients."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    claim = _admitted(world, HELP)
    first, reply, auto = RECORD["messages"]
    reply = {
        **reply,
        "references": [f"<old{n}@example.com>" for n in range(200)] + ["<m0@example.com>"],
        "subject": "Re: " + "plan " * 250,
        "sender": {"name": "B" * 300, "email": "undisclosed-recipients:;"},
        "to": [{"name": f"Reader {n}", "email": f"r{n}@example.com"} for n in range(501)],
        "headers": {"X-Trace": "v" * 2000, "Precedence": "list"},
        "attachments": [{"name": "a" * 300, "bytes": 1}] * 201,
    }
    record = {**RECORD, "messages": [first, reply, auto]}
    message = email_thread.parse(json.dumps(record)).messages[1]
    assert (len(message.references), message.references[-1]) == (200, "<m0@example.com>")
    assert (len(message.subject), len(message.to), message.to[-1].email) == (
        998,
        500,
        "r499@example.com",
    )
    assert (len(message.sender.name), message.sender.email) == (256, "")
    assert message.headers == {"precedence": "list"}
    assert (len(message.attachments), len(message.attachments[0].name)) == (200, 256)
    assert ops._put(claim, _thread(record)).status == "stored"
    assert library.copies(src.source_id) == [assigned_uri(src.source_id, "conv-1")]


def test_a_put_or_a_batch_that_writes_a_thread_is_held_to_its_budget(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a put or a batch that writes an email thread is held to a budget that
    does not price its parts, or a batch's to one past the worker's wait."""
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        worker_mail, "note_costlier_budget_shape", lambda op, shape: noted.append((op, shape))
    )
    world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread()).status == "stored"
    entry = _thread(document_id="conv-2")
    assert batches._statuses(batches._batch(claim, entry)) == ["stored"]
    shape = worker_mail.EMAIL_THREAD_SHAPE
    assert noted == [(turns.WORKER_PUT, shape), (turns.WORKER_PUT_BATCH, shape)]
    put, batch = (OP_SHAPE_BUDGETS_P99_MS[op] for op in (turns.WORKER_PUT, batches.PUT_BATCH))
    assert put[shape] >= put["transcript"]
    assert (
        batch["unfurl"] < batch[shape] < knowledge_source_worker_put_batch.client_timeout_s * 1000
    )


def test_a_batch_counts_email_threads_against_its_bound_of_threads() -> None:
    """Fails when a put_batch whose issue and email threads together pass the op's bound
    is taken: each of either shape is written alone, at a put's cost."""
    half = THREAD_ENTRIES_MAX // 2
    issues = [
        _thread(document_id=f"issue-{n}", mime_type=issue_thread.MEDIA_TYPE) for n in range(half)
    ]
    mails = [_thread(document_id=f"conv-{n}") for n in range(THREAD_ENTRIES_MAX - half + 1)]
    with pytest.raises(pydantic.ValidationError) as refused:
        KnowledgeSourceWorkerPutBatchInput(**batches._body("claim", *issues, *mails))
    assert f"at most {THREAD_ENTRIES_MAX} threads" in str(refused.value)
    KnowledgeSourceWorkerPutBatchInput(**batches._body("claim", *issues, *mails[1:]))


def test_the_worker_keeps_the_headers_the_composer_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the worker's list of the headers that mark automated mail differs from
    the composer's: a header the worker drops is one the composer never reads."""
    worker = _worker(monkeypatch, "email_thread")
    assert worker.AUTOMATED_HEADERS == mail.AUTOMATED_HEADERS
    assert worker.MEDIA_TYPE == email_thread.MEDIA_TYPE
    assert worker.FEATURE == email_thread.PUT_FEATURE
    assert push_session.EMAIL_THREAD_MEDIA_TYPE == email_thread.MEDIA_TYPE


def _parts(src: Any, document_id: str, count: int) -> list[str]:
    """The addresses of the `count` parts of the thread `document_id`."""
    return [assigned_uri(src.source_id, email_thread.part_id(document_id, n)) for n in range(count)]


def test_a_thread_sent_again_shorter_retires_its_extra_parts_before_any_part_is_written(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread sent again in fewer parts, whose write is cut after its first
    part records the new count, leaves a part past that count that no retirement of the
    thread reaches."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(45), "conv-2")).status == "stored"
    uris = _parts(src, "conv-2", 5)
    assert library.copies(src.source_id) == sorted(uris)
    write = worker_mail.worker_originals.write_discussion

    async def cut_at_the_second_part(turn: Any, copy: Any, item: Any, **kw: Any) -> Any:
        if copy.uri == uris[1]:
            raise RuntimeError("the write was cut")
        return await write(turn, copy, item, **kw)

    monkeypatch.setattr(worker_mail.worker_originals, "write_discussion", cut_at_the_second_part)
    with pytest.raises(RuntimeError):
        ops._put(claim, _thread(_long(25), "conv-2", revision="r2"))
    assert library.copies(src.source_id) == sorted(uris[:3])
    assert json.loads(library.docs[uris[0]]["metadata"])["parts"] == 3
    ops._done(claim, observations=[{"document_id": "conv-2", "kind": "gone"}])
    assert library.copies(src.source_id) == []


def test_a_first_part_whose_text_is_the_same_records_a_new_count_of_parts(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread sent again into more parts at the same revision, its first
    part's text the same, leaves the first part's count of parts as it was, so a gone
    report leaves the new part live."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(15), "conv-2")).status == "stored"
    uris = _parts(src, "conv-2", 3)
    assert library.copies(src.source_id) == sorted(uris[:2])
    assert ops._put(claim, _thread(_long(25), "conv-2")).status == "stored"
    assert json.loads(library.docs[uris[0]]["metadata"])["parts"] == 3
    ops._done(claim, observations=[{"document_id": "conv-2", "kind": "gone"}])
    assert library.copies(src.source_id) == []


def test_a_first_part_a_keep_out_holds_lets_no_part_past_its_count_in(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread that grew while a person erasure keeps its first part out
    writes a part past the count the first part's head holds, which a gone report of the
    thread would then leave live."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(15), "conv-2")).status == "stored"
    uris = _parts(src, "conv-2", 3)

    async def first_held(turn: Any, address: str, uri: str, title: str, text: str) -> Any:
        held = uri == uris[0]
        if held and uri in library.docs:
            heads[uri] = library.docs.pop(uri)  # retired, its head kept
        return turns.KeepOut(held, turns.suppression.Suppressor.of(turn.src.org, []))

    monkeypatch.setattr(turns, "keep_out", first_held)
    assert ops._put(claim, _thread(_long(25), "conv-2", revision="r2")).status == "stored"
    assert library.copies(src.source_id) == [uris[1]]
    ops._done(claim, observations=[{"document_id": "conv-2", "kind": "gone"}])
    assert library.copies(src.source_id) == []


def test_a_write_that_stops_at_a_part_keeps_the_parts_before_and_lists_the_thread_again(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread's write goes on past a part answered neither stored nor
    unchanged, answers another status than that part's, or leaves the thread listed
    current while a part holds an earlier revision, so the worker never sends it again."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(23), "conv-2")).status == "stored"
    uris = _parts(src, "conv-2", 3)
    write = worker_mail.worker_originals.write_discussion

    async def over_budget_at_the_second(turn: Any, copy: Any, item: Any, **kw: Any) -> Any:
        return "over_budget" if copy.uri == uris[1] else await write(turn, copy, item, **kw)

    monkeypatch.setattr(worker_mail.worker_originals, "write_discussion", over_budget_at_the_second)
    answer = ops._put(claim, _thread(_long(25), "conv-2", revision="r2"))
    assert (answer.status, answer.source_uri) == ("over_budget", "")
    revisions = [json.loads(library.docs[u]["metadata"])["source_revision"] for u in uris]
    assert revisions == ["r2", "r1", "r1"]
    assert [(i.document_id, i.searchable) for i in ops._stored(claim).items] == [("conv-2", False)]


def test_a_batch_whose_deadline_defers_a_later_part_keeps_the_parts_before_and_resends_it(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a batch whose unfurl deadline passes at a thread's later part rolls back
    the parts before it, answers the entry other than `not_attempted` with every entry
    after it, counts it in the metric, or leaves the thread listed current, so the worker
    never sends it again."""
    src = world.assign()
    box = _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    uris = _parts(src, "conv-2", 3)
    write = worker_mail.worker_originals.write_discussion

    async def deferred_at_the_second(turn: Any, copy: Any, item: Any, **kw: Any) -> Any:
        if copy.uri == uris[1]:
            raise unfurl_app.UnfurlDeferred()
        return await write(turn, copy, item, **kw)

    monkeypatch.setattr(worker_mail.worker_originals, "write_discussion", deferred_at_the_second)
    page_1, thread, page_2 = (
        batches._entry("page-1"),
        _thread(_long(23), "conv-2"),
        batches._entry("page-2"),
    )
    answer = batches._batch(claim, page_1, thread, page_2)
    assert batches._statuses(answer) == ["stored", "not_attempted", "not_attempted"]
    assert lane.copies(src.source_id) == sorted([assigned_uri(src.source_id, "page-1"), uris[0]])
    assert box.outcomes == []
    listed = {i.document_id: i.searchable for i in ops._stored(claim).items}
    assert listed == {"page-1": True, "conv-2": False}


def test_a_record_of_more_parts_than_the_bound_is_too_large_and_writes_nothing(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a record composed into more parts than one put writes is written in
    part, or answered other than `too_large`."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    monkeypatch.setattr(email_thread, "MAX_PARTS", 2)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(23), "conv-2")).status == "too_large"
    assert batches._statuses(batches._batch(claim, _thread(_long(23), "conv-3"))) == ["too_large"]
    assert lane.copies(src.source_id) == []


def _seed_thread(library: ops._Library, src: Any, document_id: str, count: int) -> None:
    """The `count` parts of the thread `document_id`, as an earlier turn wrote them."""
    for n in range(count):
        row = library.docs[library.seed(src.source_id, email_thread.part_id(document_id, n))]
        place = {"source_item_type": email_thread.FORMAT, "part": n} | (
            {"parts": count} if n == 0 else {}
        )
        metadata = json.loads(row["metadata"]) | {"source_document_id": document_id} | place
        row["metadata"] = json.dumps(metadata)


@pytest.mark.parametrize(("absent", "held"), [(2, False), (3, True)])
def test_the_absent_share_counts_a_thread_once_whatever_its_parts(
    world: ops._World,
    library: ops._Library,
    heads: dict[str, dict[str, Any]],
    absent: int,
    held: bool,
) -> None:
    """Fails when the share of a source one turn may retire as absent is measured against
    its copies, each part of a thread counted, while the observations count threads: a
    listing that lacks more threads than the share would retire every part of each, or
    when a thread retired as absent leaves a later part live."""
    src = world.assign(**ops.LISTED)
    threads = [f"conv-{n:02d}" for n in range(20)]
    for one in threads:
        _seed_thread(library, src, one, 3)
    claim = ops._claim().claim
    (answer,) = guard._report(claim, threads[:absent], declared=absent)
    if held:
        assert (answer.retired, answer.absent_held) == (0, absent)
        assert len(library.copies(src.source_id)) == 60
        assert (world.detail()["absent_held"], world.detail()["copies"]) == (absent, 20)
    else:
        assert (answer.retired, answer.absent_held) == (3 * absent, 0)
        assert len(library.copies(src.source_id)) == 60 - 3 * absent


def test_a_first_part_already_deleted_still_takes_its_later_parts_when_reported_gone(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread whose first part a build that writes no thread retired alone
    keeps its later parts once the document is reported gone again."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(23), "conv-2")).status == "stored"
    first, *later = _parts(src, "conv-2", 3)
    heads[first] = library.docs.pop(first)  # retired alone
    assert library.copies(src.source_id) == sorted(later)
    ops._done(claim, observations=[{"document_id": "conv-2", "kind": "gone"}])
    assert library.copies(src.source_id) == []


def test_a_thread_whose_parts_pass_one_form_field_is_retired_whole_in_chunks(
    world: ops._World, library: ops._Library, heads: dict[str, dict[str, Any]]
) -> None:
    """Fails when the later parts of a thread reported gone are read in one statement past
    one form field's bound, which ClickHouse refuses ("Field value too long") on every
    commit that reports it, or when a chunk leaves a part live."""
    src = world.assign()
    _seed_thread(library, src, "conv-2", 1200)
    widths: list[int] = []
    held = world.assigned_held

    async def measured(org: str, namespace: str, source_id: str, uris: list[str]) -> list[str]:
        widths.append(2 + sum(map(ch_params.rendered_width, uris)))  # as the field renders
        return await held(org, namespace, source_id, uris)

    world.assigned_held = measured  # type: ignore[method-assign]
    ops._done(ops._claim().claim, observations=[{"document_id": "conv-2", "kind": "gone"}])
    assert library.copies(src.source_id) == []
    assert sum(widths[1:]) > ch_params.FIELD_BYTES >= max(widths)


def test_a_thread_whose_every_message_is_automated_mail_retires_the_copy_it_held(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread sent again with every message automated mail, which the
    composer leaves out, writes a copy, answers other than `unchanged` with no address,
    or keeps the copy an earlier send stored."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread()).status == "stored"
    automated = {
        **RECORD,
        "messages": [
            {**m, "headers": {"Auto-Submitted": "auto-replied"}} for m in RECORD["messages"]
        ],
    }
    answer = ops._put(claim, _thread(automated, revision="r2"))
    assert (answer.status, answer.source_uri) == ("unchanged", "")
    assert library.copies(src.source_id) == []


def test_stored_lists_a_thread_once_and_searchable_only_while_every_part_is(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `stored` lists a thread once a part, lists it searchable while a cut
    write left a part's chunks unwritten, so the worker would never send it again, or
    reads the later parts from a replica that may be behind the turn's own writes."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(23), "conv-2")).status == "stored"
    assert ops._put(claim, _thread(document_id="conv-1")).status == "stored"
    sequential: list[bool] = []
    stored_at = world.assigned_stored_at

    async def read_at(*args: Any) -> list[dict[str, Any]]:
        sequential.append(sequential_reads_active())
        return await stored_at(*args)

    world.assigned_stored_at = read_at  # type: ignore[attr-defined]

    def listed(**fields: Any) -> list[tuple[str, bool]]:
        return sorted((i.document_id, i.searchable) for i in ops._stored(claim, **fields).items)

    assert listed() == [("conv-1", True), ("conv-2", True)]
    assert sequential == [True]  # the later parts' read
    second = _parts(src, "conv-2", 3)[1]
    library.chunked = {c for c in library.chunked if c[0] != second}
    assert listed() == [("conv-1", True), ("conv-2", False)]
    assert listed(document_ids=["conv-2"]) == [("conv-2", False)]
    # A page of later parts alone still names where the next page starts.
    pages, after = [], ""
    while True:
        page = ops._stored(claim, after=after, limit=1)
        pages.extend(i.document_id for i in page.items)
        if not (after := page.next):
            break
    assert sorted(pages) == ["conv-1", "conv-2"]


@pytest.mark.parametrize("named", [0, 1])
def test_excluding_a_thread_retires_every_part_and_each_put_is_counted(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    copies: None,
    exclusion_rows: Any,
    monkeypatch: pytest.MonkeyPatch,
    named: int,
) -> None:
    """Fails when excluding a thread by the address of any of its parts leaves a part live
    or listed, lists another address or title than its first part's, so a put of the
    thread writes it again, or when a put or a batch entry of the thread answered before
    its record is read, as an excluded document's is, is not counted in the thread
    metric."""
    src = world.assign()
    box = _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(23), "conv-2")).status == "stored"
    uris = _parts(src, "conv-2", 3)
    title = lane.docs[uris[0]]["title"]
    assert lane.docs[uris[named]]["title"] == (title if named == 0 else f"{title} (part 2)")
    answer = exclusions._exclude(add=[uris[named]])
    assert sorted(answer.retired) == sorted(uris) and answer.retired[0] == uris[named]
    (entry,) = exclusions._stored(exclusion_rows)
    assert entry == (uris[0], "conv-2", title)
    assert lane.copies(src.source_id) == []
    assert ops._stored(claim).items == []
    assert ops._put(claim, _thread(_long(23), "conv-2", revision="r2")).status == "unchanged"
    entry = _thread(_long(23), "conv-2", revision="r3")
    assert batches._statuses(batches._batch(claim, entry)) == ["unchanged"]
    assert lane.copies(src.source_id) == []
    assert box.outcomes == ["stored", "unchanged", "unchanged"]


@pytest.mark.parametrize(
    "named", [[1], [1, 2], [2, 0]], ids=["later part", "two later parts", "both kinds"]
)
def test_a_thread_excluded_by_a_later_part_is_keyed_by_its_entry_alone(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    copies: None,
    exclusion_rows: Any,
    monkeypatch: pytest.MonkeyPatch,
    named: list[int],
) -> None:
    """Fails when the audit row of an exclusion that names an email thread by the address
    of a later part keys that address or counts the thread more than once: a reader whose
    labels hide that part, who is served the row, would be told by it, and by a document
    check of the part's address, that the hidden copy exists. The row keys the entry the
    list holds, at the first part's address, which inspect shows every reader of the
    namespace, and a check of that address finds it."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(23), "conv-2")).status == "stored"
    uris = _parts(src, "conv-2", 3)
    answer, subject = exclusions._audited(exclusions._host(), add=[uris[i] for i in named])
    assert sorted(answer.retired) == sorted(uris)
    (entry,) = exclusions._stored(exclusion_rows)
    assert entry.source_uri == uris[0]
    assert (subject["add"], subject["released_hmacs"]) == (1, [])
    assert subject["address_hmacs"] == [address_hmac(exclusions.ORG, exclusions.HOME, uris[0])]

    def checked(uri: str) -> bool:
        """Whether a document check of `uri` finds the row: by the keyed hash of an
        address the value names, in `address_hmacs` or `released_hmacs`."""
        addresses = document_addresses(uri)
        match = audit_app._match_of(exclusions.ORG, addresses, (exclusions.HOME,), addresses)
        return bool(set(match.hmacs) & {*subject["address_hmacs"], *subject["released_hmacs"]})

    assert [checked(uri) for uri in uris] == [True, False, False]


@pytest.mark.parametrize("hidden", [0, 2], ids=["first-part", "last-part"])
def test_a_part_the_caller_s_labels_hide_is_neither_retired_nor_answered(
    world: ops._World,
    lane: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    copies: None,
    exclusion_rows: Any,
    monkeypatch: pytest.MonkeyPatch,
    hidden: int,
) -> None:
    """Fails when excluding a thread by the address of a part the caller reads retires,
    or names in its answer, a part whose copy carries a removal entry the caller does not
    hold, reads the other parts from such a first part, or lists that first part's title:
    the call answers as it does with that part absent. The entry is still at the first
    part's address, so the list keeps the whole thread out, and the source's next claim
    retires every part the call left, through the first part's head, live or deleted."""
    src = world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(23), "conv-2")).status == "stored"
    uris = _parts(src, "conv-2", 3)
    lane.docs[uris[hidden]]["reach_removed"] = [exclusions.LAPSED]
    exclusions.hiding(monkeypatch)

    async def label_hidden(
        org: str, namespace: str, source_uris: list[str], *, scope: Any = None, **_: Any
    ) -> set[str]:
        held = scope or await label_scope.scope(org, [namespace])
        return {
            uri
            for uri in source_uris
            if uri in lane.docs
            and not label_scope.admits({**lane.docs[uri], "namespace": namespace}, held)
        }

    monkeypatch.setattr(documents_repo, "label_hidden", label_hidden)
    # A retired copy leaves its head, deleted, with its metadata, as a tombstone does.
    delete = lane.bulk_delete

    async def tombstoned(input: Any, **kw: Any) -> None:
        for uri in input.source_uris:
            if uri in lane.docs:
                heads[uri] = dict(lane.docs[uri])
        await delete(input, **kw)

    monkeypatch.setattr(ops.kh, "handle_knowledge_bulk_delete", tombstoned)
    named = 2 - hidden  # a part the caller reads
    title = lane.docs[uris[named]]["title"]
    answer = exclusions._exclude(add=[uris[named]])
    (entry,) = exclusions._stored(exclusion_rows)
    if hidden == 0:
        # As with no first part: the named part alone, listed under its own title.
        assert answer.retired == [uris[2]]
        assert entry == (uris[0], "conv-2", title)
    else:
        assert answer.retired == [uris[0], uris[1]]
        assert entry == (uris[0], "conv-2", title)
    assert uris[hidden] in lane.docs
    assert lane.copies(src.source_id) == sorted(uri for uri in uris if uri not in answer.retired)
    # The next claim retires the parts the call left live.
    ops._done(claim)
    world.now += timedelta(days=1)
    ops._claim()
    assert lane.copies(src.source_id) == []


@pytest.mark.parametrize(
    ("attested", "acknowledged", "rule"),
    [
        (True, True, ""),
        (True, False, "credential_too_wide"),
        (False, True, "mailbox_evidence_missing"),
    ],
)
def test_a_mailbox_no_directory_reports_is_admitted_on_an_attestation_and_acknowledgement(
    world: ops._World,
    library: ops._Library,
    maps: dict[str, TurnMap],
    heads: dict[str, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    attested: bool,
    acknowledged: bool,
    rule: str,
) -> None:
    """Fails when a mailbox a table profile's turn or a push session reports as each reads
    no directory, with neither a type nor a credential's reach, stays pending for good, or
    is admitted without a person admin's attestation of its purpose and owner and the
    acknowledgement of the credential."""
    world.assign()
    box = _Mail(monkeypatch, HELP)
    attestation = Attestation("Support desk", "Support team", "2026-01-01T00:00:00+00:00")
    box.mail = MailConfig(
        rules.SHAPE,
        (HELP,),
        attestations={HELP: attestation} if attested else {},
        credential_ack=acknowledged,
    ).as_json()
    _open(world)
    first = ops._claim()
    named = [m.model_dump() for m in first.source.mailboxes]
    reported = _worker(monkeypatch, "email_thread").unreported(named)
    assert reported == [{"address": HELP}]  # as a push session's last commit reports it
    ops._done(first.claim, mailbox_evidence=reported)
    world.now += timedelta(days=1)
    answer = ops._put(ops._claim().claim, _thread())
    if rule:
        assert (answer.status, answer.reason) == ("mailbox_refused", rule)
    else:
        assert answer.status == "stored"
