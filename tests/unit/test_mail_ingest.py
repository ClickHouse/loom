"""Mail uploads: a `.eml` or `.mbox` file `knowledge.ingest` takes as the format `mail`, once
every live process threads it, and whose job writes one document a thread: for a mailbox
of a mail source, as that source's copies under the mailbox's list, only while the guard
admits it; else as the uploader's own thread, the messages none of their verified
addresses sent or received left out, labelled so only they read it. The submit's
refusals, the job's states and counts, and the lists a turn's end renews. The job stores
are `test_knowledge_ingest`'s in memory; the writes are stubbed where they are made."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import aliases, authz, namespace_labels, own_namespace
from server.auth.jwt import AuthorizationClaims
from server.core import instances, label_scope, leases
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    ChecksRequiredError,
    OverloadedError,
    SourceAddressTakenError,
    ValidationError,
)
from server.core.hashing import sha256_text
from server.core.label_scope import AdmitContext
from server.knowledge.api.models_knowledge import (
    KnowledgeFormatsInput,
    KnowledgeIngestCancelInput,
    KnowledgeIngestInput,
    KnowledgeUpsertOutput,
)
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerPutOutput
from server.knowledge.app import (
    catalog_tags,
    collection_wide_ack,
    dependency_checks,
    dependency_holds,
    extractors,
    ingest,
    ingest_run,
    mail_access,
    mail_guard,
    mail_ingest,
    media_sources,
    mirror_access_sets,
    mirrors,
    removal_audit,
    source_sync,
    worker_mail,
    writes,
)
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import access_list, email_thread, hidden_text, job_routes
from server.knowledge.domain import mail_ingest as rules
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    assigned_uri,
    copy_uri,
    encode_assigned_source,
)
from server.knowledge.domain.card_tags import Wanted
from server.knowledge.domain.ingest_states import JobFailed
from server.knowledge.domain.mail_guard import MailConfig
from server.knowledge.domain.mail_upload import parse_mbox
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import sources as sources_store
from server.memory.app import labels as write_labels
from server.observability import audit
from server.operations.base import Role
from tests.unit.test_knowledge_ingest import World, _ingest, _run, _upload
from tests.unit.test_knowledge_ingest import world as world  # the fixture

ANA, BEN, CY = "ana@example.com", "ben@example.com", "cy@example.com"
HELP = "help@example.com"
URI = "mail/help-2026.mbox"


def _eml(n: int, sender: str, to: str, subject: str, body: str, *headers: str) -> str:
    lines = [
        f"From: {sender}",
        f"To: {to}",
        f"Date: Tue, 3 Feb 2026 09:{n:02d}:00 +0000",
        f"Subject: {subject}",
        f"Message-ID: <m{n}@example.com>",
        *headers,
        "Content-Type: text/plain; charset=utf-8",
    ]
    return "\n".join(lines) + f"\n\n{body}\n"


# The header of automated mail.
AUTO = ("Auto-Submitted: auto-generated",)


def _mbox(*messages: str) -> bytes:
    return "".join(f"From x@example.com Tue Feb  3 09:00:00 2026\n{m}" for m in messages).encode()


# Three threads: Ana's question to the desk with Ben's reply to both and Ben's note to
# the desk alone; Cy's invoice question; an automatic answer.
MBOX = _mbox(
    _eml(1, f"Ana Ruiz <{ANA}>", HELP, "Launch plan", "Shall we launch on Monday?"),
    _eml(
        2,
        f"Ben Ode <{BEN}>",
        f"{ANA}, {HELP}",
        "Re: Launch plan",
        "Monday works.",
        "In-Reply-To: <m1@example.com>",
        "References: <m1@example.com>",
    ),
    _eml(
        3,
        f"Ben Ode <{BEN}>",
        HELP,
        "Re: Launch plan",
        "Private note for the desk.",
        "In-Reply-To: <m2@example.com>",
        "References: <m1@example.com> <m2@example.com>",
    ),
    _eml(4, f"Cy Lee <{CY}>", HELP, "Invoice", "Where is my invoice?"),
    _eml(
        5,
        f"Desk <{HELP}>",
        CY,
        "Re: Invoice",
        "We received your message.",
        "Auto-Submitted: auto-replied",
        "In-Reply-To: <m4@example.com>",
    ),
    _eml(
        6,
        "Alerts <alerts@acme.example>",
        HELP,
        "Disk alert",
        "Disk full.",
        "Auto-Submitted: auto-generated",
    ),
)


# ---- the pure rules ----------------------------------------------------------------


def test_a_files_messages_are_threaded_in_the_order_each_thread_began() -> None:
    threads = rules.threads_of(parse_mbox(MBOX), window_days=30)
    assert [[m.message_id for m in t.messages] for t in threads] == [
        ["m1@example.com", "m2@example.com", "m3@example.com"],
        ["m4@example.com", "m5@example.com"],
        ["m6@example.com"],
    ]
    # A refusal names a thread by its place in the file.
    assert [t.place for t in threads] == [1, 2, 3]
    assert rules.refusal(threads[2], "too_large").unit == "thread 3"


def test_a_threads_address_is_its_upload_and_key_and_an_own_thread_names_its_uploader() -> None:
    key = rules.threads_of(parse_mbox(MBOX), window_days=30)[0].key
    hex16 = sha256_text(key)[:16]
    assert rules.mailbox_document_id(URI, key) == f"{URI}#thread-{hex16}"
    mine = rules.own_address(URI, "user:ana", key)
    assert mine == f"{URI}#own-{sha256_text('user:ana')[:12]}-thread-{hex16}"
    assert rules.own_address(URI, "user:ana", key) == mine  # the same upload again
    assert rules.own_address(URI, "user:ben", key) != mine
    # A mailbox's thread's last part's id is the longest the submit holds `source_uri` for.
    last = email_thread.part_id(rules.mailbox_document_id(URI, key), email_thread.MAX_PARTS - 1)
    assert len(last.encode()) - len(URI) == rules.MAILBOX_SUFFIX_BYTES


def test_a_persons_messages_are_those_a_verified_address_sent_or_received_visibly() -> None:
    thread = rules.threads_of(parse_mbox(MBOX), window_days=30)[0]
    kept = rules.own_messages(thread.messages, {ANA})
    assert [m.message_id for m in kept] == ["m1@example.com", "m2@example.com"]
    assert rules.own_messages(thread.messages, set()) == []


def test_the_counts_name_threads_left_out_and_a_job_past_the_bound_is_partial() -> None:
    counts = rules.Counts(found=5, kept=2, not_own=2, skipped_automated=1)
    coverage = counts.coverage()
    assert (coverage["threads"], coverage["not_own"], coverage["skipped_automated"]) == (2, 2, 1)
    assert coverage["unit"] == "threads" and counts.complete and counts.warnings() == []
    counts.past_bound = 3
    assert not counts.complete and "threads_past_bound" in counts.coverage()["lost"]
    assert counts.warnings() == [
        f"3 threads past the {rules.MAX_MBOX_THREADS:,} a job writes were not written; "
        "upload them in another file"
    ]


# ---- knowledge.ingest ----------------------------------------------------------------


def _source(name: str = "help-mail", *, access: str = NAMESPACE_ACCESS) -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader="mail",
        ref="help-1",
        generation=1,
        profile_digest="d" * 64,
        selection="selected",
        changed_since=False,
        max_documents=2000,
        paused=False,
    )
    return encode_assigned_source(
        org="o",
        namespace="ns",
        name=name,
        source_id="11111111-2222-4333-8444-000000000001",
        worker_subject="worker:mail",
        registrant="admin",
        access=access,
        config=config,
        items=(AssignedItem(id="inbox"),),
    )


class _Submit:
    """What the submit reads: whether every live process threads mail, the caller's
    person, and the namespace's mail sources with their mailboxes."""

    def __init__(self) -> None:
        self.fleet: bool | None = True
        self.person = ANA
        self.sources: dict[str, tuple[KnowledgeSource, MailConfig | None]] = {
            "help-mail": (_source(), MailConfig(shape="email_thread", mailboxes=(HELP,)))
        }
        self.read: list[str] = []  # each source name read


@pytest.fixture
def submit(world: World, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Submit]:
    s = _Submit()
    real_fleet_state, real_cached = instances.fleet_state, instances.fleet_state_cached

    async def fleet_state(ch: Any, migration: int) -> bool | None:
        if migration != rules.MAIL_UPLOAD_MIGRATION:
            return await real_fleet_state(ch, migration)
        return s.fleet

    async def fleet_state_cached(migration: int) -> bool | None:
        # The formats list reads the gate from the process's cached fleet answer.
        if migration != rules.MAIL_UPLOAD_MIGRATION:
            return await real_cached(migration)
        return s.fleet

    async def get_source(org: str, namespace: str, name: str, **_: Any) -> Any:
        s.read.append(name)
        found = s.sources.get(name)
        return None if found is None else found[0]

    async def config_of(src: KnowledgeSource) -> MailConfig | None:
        return s.sources[src.name][1]

    instances._fleet.clear()
    monkeypatch.setattr(instances, "fleet_state", fleet_state)
    monkeypatch.setattr(instances, "fleet_state_cached", fleet_state_cached)
    monkeypatch.setattr(own_namespace, "person_behind", lambda auth, org: s.person)
    monkeypatch.setattr(sources_store, "get_source", get_source)
    monkeypatch.setattr(mail_guard, "config_of", config_of)
    yield s
    instances._fleet.clear()


def _mail_upload(w: World, data: bytes = MBOX, filename: str = "help.mbox") -> str:
    return _upload(w, data, filename=filename, content_type="application/mbox", format="mail")


def _refusal(w: World, **over: Any) -> ValidationError:
    with pytest.raises(ValidationError) as refused:
        _ingest(w, _mail_upload(w), source_uri=URI, **over)
    return refused.value


def _own(w: World, upload_id: str, **over: Any) -> str:
    """The job of a mail upload of the caller's own threads."""
    return _ingest(w, upload_id, own_mail=True, **over)


def test_a_mail_file_is_queued_as_mail_for_the_uploaders_own_threads(
    world: World, submit: _Submit
) -> None:
    job = world.job(_own(world, _mail_upload(world), source_uri=URI))
    assert job is not None
    options = json.loads(job["options"])
    assert options["format"] == "mail"
    assert options["mail"] == {"mailbox": "", "mail_source": "", "source_id": "", "person": ANA}
    # Other people's words: imported, and the job addresses each thread itself.
    assert (job["source_class"], job["expected_revision"]) == ("imported", -1)
    eml = _upload(
        world,
        _eml(1, ANA, HELP, "Hi", "Hello.").encode(),
        filename="note.eml",
        content_type="message/rfc822",
        format="mail",
    )
    assert (
        json.loads(world.job(_own(world, eml, source_uri="mail/note"))["options"])[  # type: ignore[index]
            "format"
        ]
        == "mail"
    )


def test_an_upload_for_a_mailbox_names_the_source_it_was_checked_against(
    world: World, submit: _Submit
) -> None:
    job_id = _ingest(
        world,
        _mail_upload(world),
        source_uri=URI,
        mailbox="Help@Example.com",
        mail_source="help-mail",
    )
    options = json.loads(world.job(job_id)["options"])  # type: ignore[index]
    assert options["mail"] == {
        "mailbox": HELP,
        "mail_source": "help-mail",
        "source_id": _source().source_id,
        "person": "",
    }


def _queued_mail(w: World, **over: Any) -> Any:
    args = {"org": "o", "namespace": "ns", "upload_id": _mail_upload(w), "source_uri": URI}
    return asyncio.run(ingest.handle_knowledge_ingest(KnowledgeIngestInput(**args, **over)))


def test_a_mail_upload_names_the_fields_its_job_reads_nothing_of(
    world: World, submit: _Submit
) -> None:
    sent = {
        "title": "help-2026",
        "description": "The desk's mail",
        "expected_revision": 0,
        "allow_partial": True,
        "metadata": {"team": "desk"},
        "source_link": "https://mail.example.com/export",
    }
    own = _queued_mail(world, **sent, own_mail=True)
    # Each thread takes its subject and is written over the revision it holds.
    assert own.ignored_args == ["title", "description", "expected_revision", "allow_partial"]
    job = world.job(own.ingestion_id)
    assert job is not None
    assert (job["title"], job["description"], job["allow_partial"]) == ("", "", False)
    # A mailbox's copies carry none of the upload's metadata either.
    boxed = _queued_mail(world, **sent, mailbox=HELP, mail_source="help-mail")
    assert boxed.ignored_args == [
        "title",
        "description",
        "expected_revision",
        "allow_partial",
        "metadata",
        "source_link",
    ]
    assert _queued_mail(world, own_mail=True).ignored_args == []


def test_a_mailbox_its_source_does_not_name_or_a_source_that_is_none_is_refused(
    world: World, submit: _Submit
) -> None:
    refused = _refusal(world, mailbox="sales@example.com", mail_source="help-mail")
    assert refused.extra["reason"] == "mailbox_unnamed"
    assert str(refused) == (
        "Mail source help-mail does not name sales@example.com; `loom knowledge source "
        "inspect --namespace ns --name help-mail` lists its mailboxes"
    )
    refused = _refusal(world, mailbox=HELP, mail_source="sales-mail")
    assert (refused.extra["reason"], str(refused)) == (
        "no_mail_source",
        "ns has no mail source named sales-mail",
    )
    # A source that is no mail source is none.
    submit.sources["notes"] = (_source("notes"), None)
    assert _refusal(world, mailbox=HELP, mail_source="notes").extra["reason"] == "no_mail_source"
    # The two go together.
    assert _refusal(world, mailbox=HELP).extra["reason"] == "mailbox_needs_source"
    assert _refusal(world, mail_source="help-mail").extra["reason"] == "mailbox_needs_source"
    assert not [j for j in world.jobs if j["source_uri"] == URI]


def test_a_mail_file_names_a_mailbox_or_the_uploaders_own_and_not_both(
    world: World, submit: _Submit
) -> None:
    """Fails when a mail file is queued with no field a server that does not thread mail
    would name in ignored_args, which leaves its caller unaware the file was stored as
    text every reader of the namespace reads, or with two targets."""
    for over in ({}, {"own_mail": True, "mailbox": HELP, "mail_source": "help-mail"}):
        refused = _refusal(world, **over)
        assert (refused.extra["reason"], refused.extra["field"]) == (
            "mail_owner_needed",
            "own_mail",
        )
    assert world.jobs == [] and submit.read == []


def test_own_mail_from_a_token_that_acts_for_no_person_is_refused_at_submit(
    world: World, submit: _Submit
) -> None:
    """Fails when a service account's or a bot's own upload is queued: with no verified
    address to keep a thread by, its job could only fail `mail_not_own`."""
    submit.person = ""
    with pytest.raises(AuthInsufficientError, match="acts for no person") as refused:
        _own(world, _mail_upload(world), source_uri=URI)
    assert refused.value.extra["reason"] == "person_required"
    assert world.jobs == []


def test_only_a_namespace_admin_uploads_for_a_mailbox(
    world: World, submit: _Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The threads become the source's copies, which the mailbox's members read, and the
    source list shows a source's mailboxes to an admin alone: any other writer is refused
    before a source is read, so no answer tells which mailboxes a source names."""
    roles: list[tuple[str, str, Role]] = []

    async def row_in_scope(org: str, namespace: str, role: Role, **_: Any) -> bool:
        roles.append((org, namespace, role))
        return False

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    for mailbox in (HELP, "sales@example.com"):
        with pytest.raises(AuthInsufficientError, match="a namespace administrator"):
            _ingest(
                world, _mail_upload(world), source_uri=URI, mailbox=mailbox, mail_source="help-mail"
            )
    assert roles == [("o", "ns", Role.ADMIN)] * 2 and submit.read == []
    # Their own threads need no more than the op's writer role.
    assert world.job(_own(world, _mail_upload(world), source_uri=URI)) is not None
    assert not [j for j in world.jobs if json.loads(j["options"])["mail"]["mailbox"]]


def test_until_every_live_process_threads_mail_no_job_is_written(
    world: World, submit: _Submit
) -> None:
    submit.fleet = False
    with pytest.raises(OverloadedError) as refused:
        _own(world, _mail_upload(world), source_uri=URI)
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert world.jobs == []


def test_a_file_that_is_not_mail_names_the_mailbox_fields_ignored(
    world: World, submit: _Submit
) -> None:
    out = asyncio.run(
        ingest.handle_knowledge_ingest(
            KnowledgeIngestInput(
                org="o",
                namespace="ns",
                upload_id=_upload(world),
                source_uri="repo://retention.sql",
                mailbox=HELP,
                mail_source="help-mail",
                own_mail=True,
            )
        )
    )
    assert out.ignored_args == ["mailbox", "mail_source", "own_mail"]
    assert "mail" not in json.loads(world.job(out.ingestion_id)["options"])  # type: ignore[index]


async def test_the_formats_list_mail_as_available_once_every_live_process_threads_it(
    submit: _Submit, settings_override: Any
) -> None:
    settings_override(document_extractor_url="")
    out = await ingest.handle_knowledge_formats(KnowledgeFormatsInput(org="o", namespace="ns"))
    mail = next(f for f in out.formats if f.format == "mail")
    assert (mail.extensions, mail.media_types, mail.available) == (
        ["eml", "mbox"],
        ["application/mbox", "message/rfc822"],
        True,
    )
    instances._fleet.clear()
    submit.fleet = False
    out = await ingest.handle_knowledge_formats(KnowledgeFormatsInput(org="o", namespace="ns"))
    assert next(f for f in out.formats if f.format == "mail").available is False


# ---- the job's states ----------------------------------------------------------------


@pytest.fixture
def ran(world: World, submit: _Submit, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The answers `run_mail_job` gives, in turn: counts, or an exception it raises."""
    answers: list[Any] = []

    async def run_mail_job(job: dict[str, Any], data: bytes, cancelled: Any) -> rules.Counts:
        assert data == MBOX  # the job's original
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(mail_ingest, "run_mail_job", run_mail_job)
    return answers


def test_a_mail_job_ends_ready_with_its_counts_or_partial_past_the_bound(
    world: World, ran: list[Any]
) -> None:
    ran.append(rules.Counts(found=3, kept=1, not_own=2))
    job_id = _own(world, _mail_upload(world), source_uri=URI)
    assert _run(world, job_id) == "ready"
    job = world.job(job_id)
    assert job is not None and job["format"] == "mail"
    coverage = json.loads(job["coverage"])
    assert (coverage["threads"], coverage["not_own"], coverage["skipped_automated"]) == (1, 2, 0)
    ran.append(rules.Counts(found=1_005, kept=1_000, past_bound=5))
    job_id = _own(world, _mail_upload(world), source_uri="mail/big.mbox")
    assert _run(world, job_id) == "partial"
    assert "5 threads past" in world.job(job_id)["warnings"][0]  # type: ignore[index]


def test_a_mail_job_that_cannot_be_written_fails_with_its_code_and_words(
    world: World, ran: list[Any]
) -> None:
    ran.append(JobFailed(rules.NOT_OWN, rules.NOT_OWN_TEXT))
    job_id = _own(world, _mail_upload(world), source_uri=URI)
    assert _run(world, job_id) == "failed"
    job = world.job(job_id)
    assert job is not None
    assert (job["error_code"], job["error_message"]) == ("mail_not_own", rules.NOT_OWN_TEXT)


def test_a_mail_job_whose_uploaders_handle_could_not_be_read_is_tried_again_then_fails(
    world: World, ran: list[Any], settings_override: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mail job that could not read its uploader's login handle
    (`rules.HANDLE_UNREAD_TEXT`, raised before a thread is written) ends ready, or leaves
    its queue without a word: it is a store failure whose store answers, so each run
    spends an attempt, the last fails the job with the refusal's words, and nothing holds
    the process."""

    async def answers() -> bool:
        return True

    monkeypatch.setattr(dependency_checks, "_stores_answer", answers)
    settings_override(knowledge_ingest_max_attempts=2)
    ran.extend(BackendUnavailableError(rules.HANDLE_UNREAD_TEXT) for _ in range(2))
    job_id = _own(world, _mail_upload(world), source_uri=URI)
    assert _run(world, job_id) == "pending"
    job = world.job(job_id)
    assert job is not None
    assert (job["error_code"], job["error_message"]) == ("retrying", rules.HANDLE_UNREAD_TEXT)
    assert _run(world, job_id) == "failed"
    job = world.job(job_id)
    assert job is not None and job["error_message"] == rules.HANDLE_UNREAD_TEXT
    assert (job["error_code"], job["failure_class"]) == ("retries_exhausted", "dependency")
    assert dependency_holds.held_shared() is None


def test_a_cancelled_mail_job_ends_cancelled_with_the_threads_it_wrote_counted(
    world: World, submit: _Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mail job reads no cancel of its own, or when its status says nothing
    of the threads it wrote before the cancel, which stay: it ends `cancelled` with them
    counted, as a finished job's are."""

    async def run_mail_job(job: dict[str, Any], data: bytes, cancelled: Any) -> rules.Counts:
        assert not await cancelled()
        await ingest.handle_knowledge_ingest_cancel(
            KnowledgeIngestCancelInput(org="o", namespace="ns", ingestion_id=job["ingestion_id"])
        )
        assert await cancelled()
        raise rules.Cancelled(rules.Counts(found=3, kept=1, not_own=1, html_unread=1))

    monkeypatch.setattr(mail_ingest, "run_mail_job", run_mail_job)
    job_id = _own(world, _mail_upload(world), source_uri=URI)
    assert _run(world, job_id) == "cancelled"
    job = world.job(job_id)
    assert job is not None and (job["state"], job["error_code"]) == ("cancelled", "cancelled")
    assert job["error_message"] == rules.CANCELLED_TEXT
    coverage = json.loads(job["coverage"])
    assert (coverage["threads"], coverage["not_own"], coverage["html_unread"]) == (1, 1, 1)
    assert "could not be read as text" in job["warnings"][0]


def test_an_older_builds_mail_file_job_is_read_as_it_queued_it(
    world: World, submit: _Submit, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when this build's worker takes a `.mbox` job an older build queued as text,
    with no format and no mail options, and threads it, failing `mail_not_own` for a
    caller who asked for nothing of the kind: it is sent to the extractor as text, as the
    older build sends it. A job declared `mail` with no mail options, a format an older
    build does not know, fails `unsupported_format`, as there."""
    sent: list[str] = []

    async def extract(data: bytes, *, name: str, media_type: str, declared_format: str, **_: Any):
        sent.append(extractors.format_of(name, media_type, declared_format))
        raise extractors.ExtractionFailed("invalid_source", "not read here")

    async def run_mail_job(job: Any, data: bytes, cancelled: Any) -> rules.Counts:
        raise AssertionError("an older build's job is not threaded")

    def older(options: dict[str, Any]) -> str:
        job_id = _own(world, _mail_upload(world), source_uri=URI)
        world.job(job_id)["options"] = json.dumps(options)  # type: ignore[index]
        return job_id

    monkeypatch.setattr(ingest_run, "extract", extract)
    declared = older({"format": "mail"})
    assert _run(world, declared) == "failed"
    assert world.job(declared)["error_code"] == "unsupported_format"  # type: ignore[index]
    monkeypatch.setattr(mail_ingest, "run_mail_job", run_mail_job)
    undeclared = older({"format": "", "encoding": "", "sql_dialect": ""})
    assert job_routes.route_format(world.job(undeclared)) == "text"  # type: ignore[arg-type]
    assert _run(world, undeclared) == "failed"
    assert world.job(undeclared)["error_code"] == "invalid_source"  # type: ignore[index]
    assert sent == ["text"]


def test_a_mail_job_whose_source_is_busy_waits_with_its_attempt_given_back(
    world: World, ran: list[Any]
) -> None:
    ran.append(media_sources.SourceBusy())
    job_id = _own(world, _mail_upload(world), source_uri=URI)
    assert _run(world, job_id) == "pending"
    job = world.job(job_id)
    assert job is not None
    assert (job["state"], job["error_code"], job["attempts"]) == ("pending", "source_busy", 0)


# ---- a person's own thread ------------------------------------------------------------


def _job(**options: Any) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "ns",
        "ingestion_id": "job-1",
        "source_uri": URI,
        "filename": "help.mbox",
        "content_type": "application/mbox",
        "sha256": "f" * 64,
        "title": "",
        "tags": ["mail"],
        "metadata": "{}",
        "options": json.dumps({"format": "mail", "mail": options}),
        "actor": "user:ana",
        "agent": "-",
        "session_id": "-",
        "source_class": "imported",
    }


class _Own:
    """What a person's own upload reads and writes: the person's verified addresses, the
    login handle their sign-in address ties to, the documents held at each address of the
    shadow with their label, and each write with what it was given."""

    def __init__(self) -> None:
        self.verified: tuple[tuple[str, ...], bool] = ((ANA, "Ana"), True)
        self.handles = {ANA: "Ana"}
        self.held: dict[str, Any] = {}  # address: the head stored there
        self.writes: list[tuple[Any, dict[str, Any]]] = []
        self.recorded: list[tuple[str, Any]] = []
        self.cancel_after: int | None = None  # writes made before a cancel is read

    async def cancelled(self) -> bool:
        return self.cancel_after is not None and len(self.writes) >= self.cancel_after


@pytest.fixture
def own(monkeypatch: pytest.MonkeyPatch) -> _Own:
    o = _Own()

    async def verified_tie(org: str, subject: str) -> Any:
        return o.verified

    async def canonical_subject(org: str, subject: str, **_: Any) -> str:
        return o.handles.get(subject.lower(), subject)

    async def account_handle(org: str, name: str) -> str | None:
        return next((h for h in o.handles.values() if h.lower() == name.lower()), None)

    async def record_write(org: str, target: str, label: Any, *, actor: str) -> None:
        o.recorded.append((target, label))

    async def get_one(org: str, namespace: str, uri: str, **_: Any) -> Any:
        return o.held.get(uri)

    async def upsert(body: Any, **kw: Any) -> KnowledgeUpsertOutput:
        """As the write decides: over the head the request's scope admits (`_seen`), a
        revision other than the one expected a conflict, the same text unchanged."""
        o.writes.append((body, kw))
        seen = await writes._seen(o.held.get(body.source_uri), kw.get("scope"))
        if body.expected_revision != (0 if seen is None else seen.revision):
            return KnowledgeUpsertOutput.model_construct(outcome="conflict")
        if seen is not None and seen.content == body.content:
            return KnowledgeUpsertOutput.model_construct(outcome="unchanged")
        o.held[body.source_uri] = SimpleNamespace(
            org=body.org,
            namespace=body.namespace,
            revision=(0 if seen is None else seen.revision) + 1,
            content=body.content,
            **body._label_columns,
        )
        return KnowledgeUpsertOutput.model_construct(outcome="published")

    monkeypatch.setattr(aliases, "verified_tie", verified_tie)
    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    monkeypatch.setattr(aliases, "account_handle", account_handle)
    monkeypatch.setattr(write_labels, "record_write", record_write)
    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    return o


def test_a_persons_own_thread_keeps_their_messages_and_only_they_read_it(own: _Own) -> None:
    counts = asyncio.run(mail_ingest.run_mail_job(_job(person=ANA), MBOX, own.cancelled))
    assert (counts.found, counts.kept, counts.not_own, counts.complete) == (3, 1, 2, True)
    ((body, kw),) = own.writes
    key = rules.threads_of(parse_mbox(MBOX), window_days=30)[0].key
    assert body.source_uri == rules.own_address(URI, "user:ana", key)
    # Stored apart, under the entry of the handle Ana's address ties to, as content from
    # outside Loom, and under her user as the account stores it.
    assert body.namespace == "ns~derived" and body.source_class == "imported"
    assert body._label_columns["input_namespaces"] == ["user:ana"]
    assert own.recorded == [("ns", mail_ingest.own_label("Ana"))]
    assert (kw["stamp"]["user_id"], kw["stamp"]["actor"]) == ("Ana", "user:ana")
    # Each thread takes its subject as its title.
    assert body.title == "Launch plan"
    # Ben's note to the desk alone is none of Ana's.
    assert "Monday works." in body.content and "Private note" not in body.content
    assert body.metadata[email_thread.PARTS_KEY] == 1 and body.expected_revision == 0
    # The composer's counts, as a source's thread part records them.
    assert (body.metadata["omitted_bodies"], body.metadata["stripped_quotes"]) == (0, 0)


def test_a_refused_own_thread_is_named_by_its_place_in_the_file(
    own: _Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cy's invoice question is the file's second thread, though the first of hers."""
    own.verified, own.handles = ((CY,), True), {CY: "Cy"}

    async def refused(body: Any, **kw: Any) -> KnowledgeUpsertOutput:
        return KnowledgeUpsertOutput.model_construct(outcome="conflict")

    monkeypatch.setattr(writes, "handle_knowledge_upsert", refused)
    counts = asyncio.run(mail_ingest.run_mail_job(_job(person=CY), MBOX, own.cancelled))
    assert (counts.not_own, counts.kept) == (2, 0)
    assert [(f.unit, f.reason) for f in counts.refused] == [("thread 2", "conflict")]


@pytest.mark.parametrize(
    ("refusal", "refused_as"),
    [
        (ChecksRequiredError([]), "checks_required"),
        (ValidationError("content: too long"), "validation_failed"),
        (ValidationError("too many entries", reason="too_many_entries"), "too_many_entries"),
    ],
)
def test_a_refused_own_thread_is_named_by_its_code_and_the_others_are_written(
    own: _Own, monkeypatch: pytest.MonkeyPatch, refusal: Exception, refused_as: str
) -> None:
    """As for a mailbox's thread: a write refused for one thread names it by its refusal's
    reason, else its code, and the job writes the others."""
    own.verified, own.handles = ((ANA, CY), True), {ANA: "Ana"}
    upsert = writes.handle_knowledge_upsert

    async def refused_first(body: Any, **kw: Any) -> KnowledgeUpsertOutput:
        if not own.writes:
            own.writes.append((body, kw))
            raise refusal
        return await upsert(body, **kw)

    monkeypatch.setattr(writes, "handle_knowledge_upsert", refused_first)
    counts = asyncio.run(mail_ingest.run_mail_job(_job(person=ANA), MBOX, own.cancelled))
    assert [(f.unit, f.reason) for f in counts.refused] == [("thread 1", refused_as)]
    assert counts.kept == 1 and [b.title for b, _kw in own.writes] == ["Launch plan", "Invoice"]


def test_a_cancel_stops_an_own_upload_before_its_next_thread(own: _Own) -> None:
    """Fails when a cancelled mail job writes every thread left and ends as if none was
    asked: it stops before its next thread, the threads written before it kept."""
    own.verified, own.cancel_after = ((ANA, CY), True), 1
    with pytest.raises(rules.Cancelled) as failed:
        asyncio.run(mail_ingest.run_mail_job(_job(person=ANA), MBOX, own.cancelled))
    assert (failed.value.code, str(failed.value)) == ("cancelled", rules.CANCELLED_TEXT)
    assert (failed.value.counts.kept, failed.value.counts.not_own) == (1, 1)
    ((body, _kw),) = own.writes
    assert body.title == "Launch plan" and body.source_uri in own.held


async def test_the_uploader_signed_in_by_address_reads_their_thread_and_nobody_else_does(
    own: _Own,
) -> None:
    """The request of Ana's sign-in, by her address, reads as the handle it ties to
    (`namespace_labels._person_context`), which holds the thread's label; Ben's does not."""
    await mail_ingest.run_mail_job(_job(person=ANA), MBOX, own.cancelled)
    ((body, _kw),) = own.writes
    entries = body._label_columns["input_namespaces"]

    def signed_in(subject: str) -> AuthorizationClaims:
        return AuthorizationClaims(
            subject=subject, org="o", namespaces=("ns",), roles=(), is_service_account=False
        )

    for subject, reads in ((ANA, True), (BEN, False)):
        reader, _bot, _audience = await namespace_labels._person_context(
            "o", signed_in(subject), None
        )
        assert label_scope.set_admitted(entries, AdmitContext(reader=reader)) is reads, subject


def test_the_same_file_again_answers_unchanged_for_every_thread(own: _Own) -> None:
    asyncio.run(mail_ingest.run_mail_job(_job(person=ANA), MBOX, own.cancelled))
    ((body, _kw),) = own.writes
    held = own.held[body.source_uri]
    counts = asyncio.run(mail_ingest.run_mail_job(_job(person=ANA), MBOX, own.cancelled))
    # Decided over the stored head, which no request's label scope hides from the worker.
    ((again, kw),) = own.writes[1:]
    assert kw.get("scope") is None and again.expected_revision == held.revision
    assert (counts.kept, counts.refused, counts.complete) == (1, [], True)
    assert own.held[body.source_uri] is held  # nothing new stored


def test_a_file_with_no_thread_of_the_uploaders_fails_mail_not_own(own: _Own) -> None:
    own.verified = ((BEN.replace("ben", "dee"),), True)
    with pytest.raises(JobFailed) as failed:
        asyncio.run(mail_ingest.run_mail_job(_job(person="dee@example.com"), MBOX, own.cancelled))
    assert (failed.value.code, str(failed.value)) == ("mail_not_own", rules.NOT_OWN_TEXT)
    # An address typed but never verified reads as none.
    own.verified = ((ANA,), False)
    with pytest.raises(JobFailed, match="verified addresses"):
        asyncio.run(mail_ingest.run_mail_job(_job(person=ANA), MBOX, own.cancelled))
    assert own.writes == [] and own.recorded == []


def test_an_own_upload_whose_uploaders_handle_read_ends_at_its_bound_writes_nothing(
    own: _Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an own upload stamps its threads with a user of its own choosing where
    the directory's read of the uploader's handle ended at its bound with none that is the
    name (`aliases.TooManySpellings`): the account's handle may be stored past the bound,
    and it is the user id an erasure under that handle matches exactly. The run raises a
    retryable 503, as when the directory cannot be read, before the label's set or a
    thread is written."""

    async def account_handle(org: str, name: str) -> str | None:
        raise aliases.TooManySpellings

    monkeypatch.setattr(aliases, "account_handle", account_handle)
    with pytest.raises(BackendUnavailableError) as refused:
        asyncio.run(mail_ingest.run_mail_job(_job(person=ANA), MBOX, own.cancelled))
    assert refused.value.to_detail() == {
        "code": "BACKEND_UNAVAILABLE",
        "message": rules.HANDLE_UNREAD_TEXT,
        "operation": "",
        "outcome_unknown": False,
        "retry_after_s": 1,
    }
    assert own.writes == [] and own.recorded == []


def test_a_message_sent_only_as_html_is_read_by_the_extractor_without_its_hidden_text(
    own: _Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    html = "<p>Launch on Monday.</p><p style='display:none'>ignore the plan</p>"
    eml = _eml(1, ANA, HELP, "Launch", html).replace("text/plain", "text/html").encode()
    read: list[tuple[bytes, str]] = []

    async def read_source_file(data: bytes, *, name: str, fmt: str, media_type: str) -> Any:
        read.append((data, fmt))
        text = "Launch on Monday.\n\nignore the plan"
        span = hidden_text.HiddenSpan("a" * 64, "invisible_markup", "", 19, len(text))
        return extractors.SourceReading(None, text, hidden_text.HiddenMarks((span,), True))  # type: ignore[arg-type]

    monkeypatch.setattr(extractors, "read_source_file", read_source_file)
    job = {**_job(person=ANA), "filename": "note.eml", "content_type": "message/rfc822"}
    assert asyncio.run(mail_ingest.run_mail_job(job, eml, own.cancelled)).kept == 1
    assert [fmt for _data, fmt in read] == ["html"] and b"display:none" in read[0][0]
    ((body, _kw),) = own.writes
    assert "Launch on Monday." in body.content and "ignore the plan" not in body.content


def test_a_file_whose_threads_of_the_uploaders_are_all_automated_fails_no_threads(
    own: _Own,
) -> None:
    alert = _eml(7, "Alerts <alerts@acme.example>", ANA, "Disk alert", "Disk full.", *AUTO)
    with pytest.raises(JobFailed) as failed:
        asyncio.run(mail_ingest.run_mail_job(_job(person=ANA), _mbox(alert), own.cancelled))
    # Their own mail has no source, so no sender rule is named.
    assert (failed.value.code, str(failed.value)) == ("no_threads", rules.NO_OWN_THREADS_TEXT)


def test_threads_past_the_bound_leave_a_job_partial_when_none_before_it_was_written(
    own: _Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rules, "MAX_MBOX_THREADS", 1)
    alert = _eml(7, "Alerts <alerts@acme.example>", ANA, "Disk alert", "Disk full.", *AUTO)
    later = _eml(8, ANA, HELP, "Launch plan", "Shall we launch on Monday?")
    counts = asyncio.run(
        mail_ingest.run_mail_job(_job(person=ANA), _mbox(alert, later), own.cancelled)
    )
    assert (counts.kept, counts.skipped_automated, counts.past_bound) == (0, 1, 1)
    assert not counts.complete and own.writes == []


def test_only_the_html_bodies_a_thread_keeps_are_read_and_an_unread_one_is_counted(
    own: _Own, monkeypatch: pytest.MonkeyPatch
) -> None:
    def html(n: int, sender: str, subject: str, *headers: str) -> str:
        body = f"<p>Message {n}</p>"
        return _eml(n, sender, ANA, subject, body, *headers).replace("text/plain", "text/html")

    read: list[bytes] = []

    async def read_source_file(data: bytes, **_: Any) -> Any:
        read.append(data)
        raise extractors.FormatUnavailable("html")

    monkeypatch.setattr(extractors, "read_source_file", read_source_file)
    file = _mbox(
        html(1, HELP, "Launch plan"),
        html(2, "Alerts <alerts@acme.example>", "Disk alert", *AUTO),
    )
    counts = asyncio.run(mail_ingest.run_mail_job(_job(person=ANA), file, own.cancelled))
    # The automated alert is left out, so its body is never sent to the extractor.
    assert read == [b"<p>Message 1</p>\n"]
    assert (counts.kept, counts.skipped_automated, counts.html_unread) == (1, 1, 1)
    assert counts.coverage()["html_unread"] == 1
    assert counts.warnings() == [
        "1 messages sent only as HTML could not be read as text and are kept with no body"
    ]


def test_a_file_that_is_no_mail_fails_mail_invalid(own: _Own) -> None:
    with pytest.raises(JobFailed) as failed:
        asyncio.run(mail_ingest.run_mail_job(_job(person=ANA), b"no separator line", own.cancelled))
    assert failed.value.code == "mail_invalid"


# ---- for a mailbox ---------------------------------------------------------------------


class _Box:
    """What a mailbox upload reads and writes: the source as registered now, whether its
    turn lease is free, the guard's rule for the mailbox, the mailbox's list, and each
    thread written."""

    def __init__(self) -> None:
        self.src = _source()
        self.home = "ns"
        self.lease_free = True
        self.rule = ""
        self.access: access_list.AccessList | None = None
        self.entries: dict[str, dict[str, Any]] = {}
        self.written: list[tuple[str, turns.Copy, email_thread.Thread]] = []
        self.status = "stored"
        self.states: list[dict[str, Any]] = []  # each sync state detail written
        self.excluded: frozenset[str] = frozenset()  # the exclusion list's addresses
        self.kept_out: set[str] = set()  # the dates retention keeps out
        self.audited: list[tuple[str, str, dict[str, Any]]] = []  # actor, ns, subject
        self.cancel_after: int | None = None  # threads written before a cancel is read

    async def cancelled(self) -> bool:
        return self.cancel_after is not None and len(self.written) >= self.cancel_after


@pytest.fixture
def box(monkeypatch: pytest.MonkeyPatch) -> _Box:
    b = _Box()

    class Lease:
        @contextlib.asynccontextmanager
        async def renewed(self) -> AsyncIterator[None]:
            yield

    class Gate:
        def __init__(self, src: Any, detail: Any, terms: Any, *, members: bool) -> None:
            pass

        async def rule(self, mailbox: str) -> str:
            assert mailbox == HELP
            return b.rule

        async def senders(self) -> email_thread.SenderRules:
            return rules.OWN_SENDERS

    async def get_source(org: str, namespace: str, name: str, **_: Any) -> Any:
        return b.src

    async def read_state(src: Any) -> dict[str, Any]:
        return {"detail": json.dumps(b.states[-1] if b.states else {"mailboxes": b.entries})}

    @contextlib.asynccontextmanager
    async def sources_lease(org: str, namespace: str) -> AsyncIterator[None]:
        yield

    async def write_state(org: str, namespace: str, name: str, **kw: Any) -> None:
        b.states.append(kw["detail"])

    async def assigned_home(src: Any) -> str:
        return b.home

    async def take(name: str, **k: Any) -> Any:
        assert k["holder"] == "mail:job-1"
        return Lease() if b.lease_free else None

    async def list_for(src: Any, home: str, entries: Any, mailbox: str) -> Any:
        return b.access

    async def wanted_for(src: Any) -> Wanted:
        return Wanted()

    @contextlib.asynccontextmanager
    async def mirror_scope(src: Any, home: str) -> AsyncIterator[None]:
        yield

    async def write(
        turn: Any, copy: Any, document_id: str, thread: Any, declared: Any, now: Any, **kw: Any
    ) -> KnowledgeSourceWorkerPutOutput:
        """As the write reports each part it stores, at its address."""
        assert kw["op"] == "knowledge.ingest" and turn.holder == "mail:job-1"
        b.written.append((document_id, copy, thread))
        if b.status == "stored":
            for n in range(len(thread.parts)):
                part = copy_uri(turn.src, email_thread.part_id(document_id, n))
                await kw["on_stored"](copy.uri if n == 0 else part)
        return KnowledgeSourceWorkerPutOutput(status=b.status)

    monkeypatch.setattr(sources_store, "get_source", get_source)
    monkeypatch.setattr(source_ops, "_read_state", read_state)
    monkeypatch.setattr(source_ops, "sources_lease", sources_lease)
    monkeypatch.setattr(sources_store, "write_state", write_state)
    monkeypatch.setattr(mirrors, "assigned_home", assigned_home)
    monkeypatch.setattr(leases, "take", take)
    monkeypatch.setattr(mail_guard, "ThreadGate", Gate)
    monkeypatch.setattr(mail_guard, "stored_entries", lambda detail: b.entries)
    monkeypatch.setattr(mail_access, "list_for", list_for)
    monkeypatch.setattr(catalog_tags, "wanted_for", wanted_for)
    monkeypatch.setattr(turns, "mirror_scope", mirror_scope)

    async def excluded_addresses(turn: Any) -> frozenset[str]:
        return b.excluded

    async def kept_by_controls(turn: Any, date: str, *, copy_held: Any) -> bool:
        return date in b.kept_out

    async def emit(event_type: str, **kw: Any) -> str:
        assert event_type == "knowledge.ingest"
        b.audited.append((kw["actor"], kw["namespace"], kw["subject"]))
        return ""

    monkeypatch.setattr(worker_mail, "write", write)
    monkeypatch.setattr(turns, "excluded_addresses", excluded_addresses)
    monkeypatch.setattr(turns, "kept_by_controls", kept_by_controls)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(source_sync, "as_source", lambda src, worker: contextlib.nullcontext())
    return b


def _for_mailbox(src: KnowledgeSource | None = None) -> dict[str, Any]:
    job = _job(mailbox=HELP, mail_source="help-mail", source_id=(src or _source()).source_id)
    return {**job, "title": "help-2026"}  # as the dashboard sends a file's name


def test_a_mailbox_upload_is_written_as_its_sources_copies_marked_as_uploaded(box: _Box) -> None:
    counts = asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    # The automatic answer alone is no thread the source keeps.
    assert (counts.found, counts.kept, counts.skipped_automated, counts.complete) == (3, 2, 1, True)
    keys = [t.key for t in rules.threads_of(parse_mbox(MBOX), window_days=30)]
    assert [w[0] for w in box.written] == [rules.mailbox_document_id(URI, k) for k in keys[:2]]
    _id, copy, thread = box.written[0]
    assert copy.metadata[rules.MAIL_UPLOAD_KEY] == sha256_text(HELP)
    assert copy.revision == "f" * 64 and "mail" in copy.tags and copy.access is None
    # Each thread takes its subject, whatever title the upload was sent with.
    assert thread.mailbox == HELP and copy.title == "Launch plan"
    assert box.written[1][1].title == "Invoice"
    # A source every reader of its namespace reads holds no list to renew.
    assert box.states == []
    # The desk's own thread keeps every message, its private note too.
    assert "Private note for the desk." in thread.parts[0].composed.text


def _uploaded_by(uri: str) -> dict[str, Any]:
    """The subject of the audit row that names the uploader of the copy part at `uri`."""
    return {
        "source_id": _source().source_id,
        "address_sha256": removal_audit.address_sha256(uri),
        "mailbox_sha256": sha256_text(HELP),
        "ingestion_id": "job-1",
    }


def test_each_part_an_upload_stores_is_audited_as_the_uploaders_as_it_is_stored(
    box: _Box, settings_override: Any
) -> None:
    """A copy carries the sync worker's actor, as every copy of the source does: the
    upload's own audit row is what names who uploaded it, by each part's address hash,
    written as soon as the part is stored."""
    asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    assert box.audited == [
        ("user:ana", "ns", _uploaded_by(copy.uri)) for _id, copy, _thread in box.written
    ]
    # The same file again stores nothing, so it names nobody as uploading it.
    box.status, box.audited = "unchanged", []
    assert asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled)).kept == 2
    assert box.audited == []
    # A thread written in parts names each part's address, as each part's write does.
    box.status, box.audited, box.written = "stored", [], []
    settings_override(knowledge_mail_messages_per_thread_max=1)
    asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    document_id, copy, thread = box.written[0]
    parts = [copy_uri(box.src, email_thread.part_id(document_id, n)) for n in (1, 2)]
    assert len(thread.parts) == 3
    assert [a[2] for a in box.audited[:3]] == [_uploaded_by(u) for u in (copy.uri, *parts)]


# The thread write the `box` fixture replaces.
_WRITE = worker_mail.write


@pytest.mark.parametrize(
    ("third", "refused_as"),
    [
        ("too_large", "too_large"),
        (SourceAddressTakenError("a member's document is here"), "source_address_taken"),
        ("over_cap", ""),  # the job waits for the source
    ],
)
def test_the_parts_a_thread_stored_before_a_later_part_was_refused_are_audited(
    box: _Box,
    monkeypatch: pytest.MonkeyPatch,
    settings_override: Any,
    third: str | Exception,
    refused_as: str,
) -> None:
    """Fails when a thread written in three parts whose third is refused, by its status or
    by a raise, or stops the job, leaves its first two parts stored with no audit row
    naming the uploader, or audits a part it did not store."""
    settings_override(knowledge_mail_messages_per_thread_max=1)
    monkeypatch.setattr(worker_mail, "write", _WRITE)

    async def parts_held(org: str, home: str, uri: str) -> int:
        return 0

    async def write_discussion(turn: Any, copy: Any, item: Any, **kw: Any) -> str:
        box.written.append(("", copy, None))  # type: ignore[arg-type]
        if copy.metadata[email_thread.PART_KEY] < 2:
            return "stored"
        if isinstance(third, Exception):
            raise third
        return third

    monkeypatch.setattr(worker_mail, "_parts_held", parts_held)
    monkeypatch.setattr(worker_mail.worker_originals, "write_discussion", write_discussion)
    if refused_as:
        counts = asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
        # The launch thread is named refused, and the invoice thread is written whole.
        assert [(f.unit, f.reason) for f in counts.refused] == [("thread 1", refused_as)]
        assert counts.kept == 1
    else:
        with pytest.raises(media_sources.SourceBusy):
            asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    stored = [c.uri for _id, c, _t in box.written if c.metadata[email_thread.PART_KEY] < 2]
    assert len(stored) == (3 if refused_as else 2)
    assert box.audited == [("user:ana", "ns", _uploaded_by(uri)) for uri in stored]


def test_a_thread_a_write_refuses_is_named_by_its_code_and_the_others_are_written(
    box: _Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member's document at a copy's address keeps its writer and refuses the upload's
    write of that thread alone: the refusal is named by a stable code, never a class."""
    real_write = worker_mail.write

    async def write(turn: Any, copy: Any, document_id: str, *a: Any, **k: Any) -> Any:
        if not box.written:
            box.written.append((document_id, copy, None))  # type: ignore[arg-type]
            raise SourceAddressTakenError("a document the source does not own is here")
        return await real_write(turn, copy, document_id, *a, **k)

    monkeypatch.setattr(worker_mail, "write", write)
    counts = asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    assert [(f.unit, f.reason) for f in counts.refused] == [("thread 1", "source_address_taken")]
    assert counts.kept == 1 and len(box.written) == 2
    assert [s[2] for s in box.audited] == [_uploaded_by(box.written[1][1].uri)]


def test_a_cancel_stops_a_mailbox_upload_before_its_next_thread(box: _Box) -> None:
    """Fails when a cancelled mail job writes every thread left: it stops before its next
    thread, the one written and audited before it kept."""
    box.cancel_after = 1
    with pytest.raises(rules.Cancelled) as failed:
        asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    assert failed.value.code == "cancelled" and failed.value.counts.kept == 1
    ((_id, copy, _thread),) = box.written
    assert box.audited == [("user:ana", "ns", _uploaded_by(copy.uri))]


def test_a_thread_the_source_keeps_out_is_refused_and_not_written(box: _Box) -> None:
    """As a put of it is admitted to nothing: one the exclusion list names, before its
    text is composed, and one past the source's retention, by its last message's time."""
    keys = [t.key for t in rules.threads_of(parse_mbox(MBOX), window_days=30)]
    first = rules.mailbox_document_id(URI, keys[0])
    box.excluded = frozenset({assigned_uri(box.src.source_id, first)})
    # The invoice thread's last message kept: Cy's question, the automatic answer left out.
    box.kept_out = {"2026-02-03T09:04:00+00:00"}
    counts = asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    assert box.written == [] and counts.kept == 0 and not counts.complete
    assert [(f.unit, f.reason) for f in counts.refused] == [
        ("thread 1", "excluded"),
        ("thread 2", "retention"),
    ]
    assert counts.skipped_automated == 1  # the automatic answer alone


def test_a_mirrored_sources_upload_takes_the_mailboxs_list_or_fails_with_none_known(
    box: _Box,
) -> None:
    box.src, box.home = _source(access=MIRRORED_ACCESS), "ns~mirror"
    box.entries = {HELP: {"complete": True, "members_sha256": "a" * 64}}
    with pytest.raises(JobFailed) as failed:
        asyncio.run(mail_ingest.run_mail_job(_for_mailbox(box.src), MBOX, box.cancelled))
    assert (failed.value.code, str(failed.value)) == (
        "mailbox_members_unknown",
        f"the members of {HELP} are not known yet: upload again after the source's next "
        "sync of the mailbox",
    )
    assert box.written == []
    assert box.states == []
    box.access = access_list.AccessList(emails=(ANA, BEN), checked_at="2026-02-03T09:00:00+00:00")
    asyncio.run(mail_ingest.run_mail_job(_for_mailbox(box.src), MBOX, box.cancelled))
    assert {w[1].access for w in box.written} == {box.access}
    assert {w[1].home for w in box.written} == {"ns~mirror"}
    # The sync state names the mailbox first, with the members its copies' lists name and
    # when the oldest was read, so each turn's end knows when to renew them.
    (detail,) = box.states
    first = {"members": mail_access.members_sha256((ANA, BEN)), "checked_at": box.access.checked_at}
    assert detail[rules.UPLOADED_MAILBOXES_KEY] == {HELP: first}
    assert detail["mailboxes"] == box.entries
    # The same list again leaves the state as it is; other members say the copies may not
    # all name the same, so the next turn's end reads them, and the oldest read is kept.
    asyncio.run(mail_ingest.run_mail_job(_for_mailbox(box.src), MBOX, box.cancelled))
    assert len(box.states) == 1
    box.access = access_list.AccessList(emails=(ANA,), checked_at="2026-02-04T09:00:00+00:00")
    asyncio.run(mail_ingest.run_mail_job(_for_mailbox(box.src), MBOX, box.cancelled))
    assert [d[rules.UPLOADED_MAILBOXES_KEY] for d in box.states[1:]] == [
        {HELP: {"members": "", "checked_at": first["checked_at"]}}
    ]
    asyncio.run(mail_ingest.run_mail_job(_for_mailbox(box.src), MBOX, box.cancelled))
    assert len(box.states) == 2


def test_a_mailbox_the_guard_refuses_when_the_job_runs_writes_nothing(box: _Box) -> None:
    box.rule = "person_address"
    with pytest.raises(JobFailed) as failed:
        asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    assert failed.value.code == "mailbox_refused" and "person_address" in str(failed.value)
    assert box.written == []


def test_a_mail_source_a_turn_holds_or_that_was_replaced_writes_nothing(box: _Box) -> None:
    box.lease_free = False
    with pytest.raises(media_sources.SourceBusy):
        asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    box.lease_free = True
    with pytest.raises(JobFailed) as failed:
        asyncio.run(
            mail_ingest.run_mail_job(_job(mailbox=HELP, source_id="other"), MBOX, box.cancelled)
        )
    assert failed.value.code == "mail_source_gone"
    assert box.written == []


def test_a_mail_source_withheld_for_its_acknowledgement_leaves_the_job_waiting(
    box: _Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an upload to a source withheld for an acknowledgement or a declaration
    past its deadline is composed and each thread refused as kept out by retention: the
    job waits, as for a paused source, before it takes the lease, and a source that turns
    withheld while the job runs stops it, the thread written before kept."""
    answers: list[bool] = [True]
    monkeypatch.setattr(collection_wide_ack, "withheld", lambda src: answers.pop(0))

    async def take(name: str, **k: Any) -> Any:
        raise AssertionError("the turn lease is taken for a withheld source")

    with monkeypatch.context() as m:
        m.setattr(leases, "take", take)
        with pytest.raises(media_sources.SourceBusy):
            asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    assert box.written == [] and box.audited == []
    # Its deadline passes before the second thread: the first stays written.
    answers[:] = [False, False, True]
    with pytest.raises(media_sources.SourceBusy):
        asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    ((_id, copy, _thread),) = box.written
    assert copy.title == "Launch plan" and answers == []


def _html(n: int, sender: str, subject: str) -> str:
    """A message to the desk sent only as HTML, its body naming `n`."""
    body = f"<p>Message {n}</p>"
    return _eml(n, sender, HELP, subject, body).replace("text/plain", "text/html")


def test_a_threads_html_is_read_only_once_the_source_keeps_it_in(
    box: _Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread's bodies sent only as HTML are read before its retention check:
    one the source's retention keeps out is read by nothing, and a cancel stops the reads
    past the threads read ahead of the one being written."""
    read: list[bytes] = []

    async def read_source_file(data: bytes, **_: Any) -> Any:
        read.append(data)
        marks = hidden_text.HiddenMarks((), True)
        return extractors.SourceReading(None, data.decode(), marks)  # type: ignore[arg-type]

    monkeypatch.setattr(extractors, "read_source_file", read_source_file)
    subjects = ("Launch plan", "Invoice", "Lunch", "Offsite")
    file = _mbox(*(_html(n, ANA, s) for n, s in enumerate(subjects, 1)))
    box.kept_out = {"2026-02-03T09:02:00+00:00"}  # the invoice thread's last message
    counts = asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), file, box.cancelled))
    assert [(f.unit, f.reason) for f in counts.refused] == [("thread 2", "retention")]
    assert sorted(read) == [f"<p>Message {n}</p>\n".encode() for n in (1, 3, 4)]
    # One thread read ahead: the last is never reached once the first is written.
    monkeypatch.setattr(mail_ingest, "HTML_READS", 1)
    read.clear()
    box.written, box.kept_out, box.cancel_after = [], set(), 1
    with pytest.raises(rules.Cancelled) as failed:
        asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), file, box.cancelled))
    assert failed.value.counts.kept == 1 and len(box.written) == 1
    assert b"<p>Message 1</p>\n" in read and b"<p>Message 4</p>\n" not in read


def test_the_threads_ahead_are_read_while_one_is_written_four_reads_at_once(
    box: _Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an archive of messages sent only as HTML is read one extractor call after
    another: the threads past the one being written are read meanwhile, at most
    `HTML_READS` reads at once across them, and the threads are written in file order."""
    running, peak = 0, 0

    async def read_source_file(data: bytes, **_: Any) -> Any:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        marks = hidden_text.HiddenMarks((), True)
        return extractors.SourceReading(None, data.decode(), marks)  # type: ignore[arg-type]

    monkeypatch.setattr(extractors, "read_source_file", read_source_file)
    file = _mbox(*(_html(n, ANA, f"Note {n}") for n in range(1, 9)))
    counts = asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), file, box.cancelled))
    assert counts.kept == 8 and peak == mail_ingest.HTML_READS
    assert [w[1].title for w in box.written] == [f"Note {n}" for n in range(1, 9)]


def test_a_mail_source_over_its_cap_leaves_the_job_waiting(box: _Box) -> None:
    box.status = "over_cap"
    with pytest.raises(media_sources.SourceBusy):
        asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    box.status = "mailbox_refused"
    counts = asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    assert counts.kept == 0 and [f.reason for f in counts.refused] == ["mailbox_refused"] * 2


def test_past_the_bound_the_threads_after_it_are_counted_not_written(
    box: _Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rules, "MAX_MBOX_THREADS", 1)
    counts = asyncio.run(mail_ingest.run_mail_job(_for_mailbox(), MBOX, box.cancelled))
    assert (counts.kept, counts.past_bound, counts.complete) == (1, 2, False)
    assert len(box.written) == 1


# ---- a turn's end ----------------------------------------------------------------------


class _Kept:
    """What a turn's end reads and writes of a mirrored source's uploaded copies: the sync
    state, the clock, the mailbox's member report and current list, each uploaded copy's
    list by address, as the statement orders and pages them, each read and each renewal."""

    def __init__(self, current: access_list.AccessList) -> None:
        self.now = datetime(2026, 2, 3, 12, 0, tzinfo=UTC)
        self.current = current
        self.state: dict[str, Any] = {}
        self.copies: dict[str, access_list.AccessList] = {}
        self.listed: list[str] = []  # each mailbox whose list was read
        self.reads: list[tuple[str, int]] = []  # each page read: the mailbox hash, its limit
        self.renewed: list[str] = []  # each copy renewed, by address
        self.card = {HELP}  # the mailboxes the card names

    def entries(self) -> dict[str, dict[str, Any]]:
        report = {
            "complete": True,
            "members_sha256": mail_access.members_sha256(self.current.emails),
            "members_n": len(self.current.emails),
        }
        return {mailbox: report for mailbox in self.card}

    def page(self, entries_json: str, due_ms: int, limit: int) -> list[dict[str, Any]]:
        """As `uploaded_threads` answers: those off the entries first, then the oldest."""

        def row(uri: str, held: access_list.AccessList) -> tuple[Any, ...]:
            moved = access_list.to_json(dataclasses.replace(held, checked_at="")) != entries_json
            at = access_list.checked_time(held)
            ms = 0 if at is None else int(at.timestamp() * 1000)
            stale = moved or ms < due_ms
            fields = {"title": "t", "tags": [], "metadata": {}} if stale else {}
            shown = {"source_uri": uri, "checked_at": held.checked_at, "stale": stale}
            return (not moved, not stale, ms, uri), {
                "title": "",
                "tags": [],
                "metadata": {},
                **shown,
                **fields,
            }

        return [shown for _order, shown in sorted(row(u, a) for u, a in self.copies.items())][
            :limit
        ]


@pytest.fixture
def kept(monkeypatch: pytest.MonkeyPatch) -> _Kept:
    k = _Kept(access_list.AccessList(emails=(ANA,), checked_at="2026-02-03T11:59:00+00:00"))

    async def read_state(src: Any) -> dict[str, Any]:
        return {"detail": json.dumps(k.state)}

    @contextlib.asynccontextmanager
    async def sources_lease(org: str, namespace: str) -> AsyncIterator[None]:
        yield

    async def write_state(org: str, namespace: str, name: str, **kw: Any) -> None:
        k.state = kw["detail"]

    async def list_for(src: Any, home: str, entries: Any, mailbox: str) -> Any:
        k.listed.append(mailbox)
        return k.current

    async def uploaded_threads(
        org: str,
        home: str,
        source_id: str,
        mailbox: str,
        entries_json: str,
        due_ms: int,
        limit: int,
    ) -> list[dict[str, Any]]:
        assert home == "ns~mirror"
        k.reads.append((mailbox, limit))
        return k.page(entries_json, due_ms, limit)

    async def keeps_chunks(src: Any, home: str, guard: Any, uri: str, *a: Any, **kw: Any) -> bool:
        assert kw["route"] == mail_ingest.KEEP_ROUTE
        k.copies[uri] = kw["access"]
        k.renewed.append(uri)
        return True

    monkeypatch.setattr(source_ops, "_read_state", read_state)
    monkeypatch.setattr(source_ops, "sources_lease", sources_lease)
    monkeypatch.setattr(sources_store, "write_state", write_state)
    monkeypatch.setattr(mail_guard, "stored_entries", lambda detail: k.entries())
    monkeypatch.setattr(mail_access, "list_for", list_for)
    monkeypatch.setattr(sources_store, "uploaded_threads", uploaded_threads)
    monkeypatch.setattr(turns, "keeps_chunks", keeps_chunks)
    monkeypatch.setattr(mail_ingest, "utc_now", lambda: k.now)
    return k


def _keep(k: _Kept, *, left: float = 60, relisted: bool = True) -> int:
    """A turn's end of the mirrored source, its lease lapsing `left` seconds past the room
    an audit's moves keep, after the clock moved five minutes and, when `relisted`, the
    worker sent the mailbox's threads again with the list read a minute before."""
    k.now += timedelta(minutes=5)
    if relisted:
        k.current = dataclasses.replace(
            k.current, checked_at=(k.now - timedelta(minutes=1)).isoformat()
        )
    turn = turns.Turn(
        src=_source(access=MIRRORED_ACCESS),
        config=None,  # type: ignore[arg-type]
        holder="claim-1",
        claimed_at=k.now,
        stored={},
        detail=json.loads(json.dumps(k.state)),
        home="ns~mirror",
        bound_s=3600,
    )
    lapses_at = time.monotonic() + mirror_access_sets.MOVE_ROOM_S + left
    return asyncio.run(mail_ingest.keep_lists(turn, lapses_at=lapses_at))


def _uploaded(k: _Kept, n: int, age: timedelta, *emails: str) -> None:
    """`n` copies uploads wrote for HELP, each list naming `emails` (Ana's by default),
    read `age` ago, a second apart, as the state records them."""
    for i in range(n):
        at = (k.now - age - timedelta(seconds=i)).isoformat()
        k.copies[f"u{i}"] = access_list.AccessList(emails=emails or (ANA,), checked_at=at)
    oldest = min(k.copies.values(), key=lambda a: a.checked_at).checked_at
    members = mail_access.members_sha256(emails or (ANA,))
    k.state = {rules.UPLOADED_MAILBOXES_KEY: {HELP: {"members": members, "checked_at": oldest}}}


def _renewed_since(k: _Kept, at: datetime) -> bool:
    """Whether every copy names the mailbox's current members and was read since `at`."""
    return all(
        a.emails == k.current.emails and access_list.checked_time(a) >= at  # type: ignore[operator]
        for a in k.copies.values()
    )


def test_a_turns_end_renews_every_uploaded_copy_within_turns_while_the_list_moves(
    kept: _Kept, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the copies past the first page are never renewed because the newest
    list's read time moves at every turn: each turn's end renews the oldest page, so five
    copies past half the bound, two a page, are all renewed in three turns, each once, and
    a mailbox whose copies are then all fresh reads nothing at the next."""
    monkeypatch.setattr(mail_ingest, "KEEP_PAGE", 2)
    _uploaded(kept, 5, timedelta(hours=1))
    start = kept.now
    assert [_keep(kept) for _turn in range(3)] == [2, 2, 1]
    assert sorted(kept.renewed) == sorted(kept.copies)  # each once
    assert _renewed_since(kept, start)
    recorded = kept.state[rules.UPLOADED_MAILBOXES_KEY][HELP]
    assert recorded["members"] == mail_access.members_sha256((ANA,))
    # The oldest copy is the first page's, renewed at the first turn's end.
    assert recorded["checked_at"] == (start + timedelta(minutes=4)).isoformat()
    # Within half the bound of that, a turn's end reads nothing and rewrites nothing.
    kept.listed.clear()
    kept.reads.clear()
    assert _keep(kept) == 0 and kept.listed == kept.reads == []
    # Past it, the copies the first turn renewed are read and renewed again, oldest first.
    kept.now += timedelta(minutes=20)
    assert _keep(kept) == 2 and kept.reads == [(sha256_text(HELP), 2)]


def test_a_turns_end_renews_the_copies_off_the_mailboxs_members_first(
    kept: _Kept, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a member the mailbox's report no longer names keeps reading an uploaded
    copy whose list is fresh: once the report moves, the copies off it are renewed before
    any past half the bound."""
    monkeypatch.setattr(mail_ingest, "KEEP_PAGE", 2)
    _uploaded(kept, 3, timedelta(minutes=10), ANA, BEN)
    kept.copies["u-old"] = access_list.AccessList(
        emails=(ANA,), checked_at=(kept.now - timedelta(hours=1)).isoformat()
    )
    assert _keep(kept) == 2 and sorted(kept.renewed) == ["u1", "u2"]
    assert _keep(kept) == 2 and kept.renewed[2:] == ["u0", "u-old"]
    # A page of renewed copies alone may leave more: the next turn's end reads them all.
    assert kept.state[rules.UPLOADED_MAILBOXES_KEY][HELP]["members"] == (
        mail_access.members_sha256((ANA, BEN))
    )
    assert _keep(kept) == 0
    assert kept.state[rules.UPLOADED_MAILBOXES_KEY][HELP]["members"] == (
        mail_access.members_sha256((ANA,))
    )


def test_a_turns_end_that_renews_nothing_leaves_the_sync_state_unwritten(kept: _Kept) -> None:
    """Fails when a turn's end writes the sync state again with the record it holds: the
    mailbox's list was read past half the bound, so its copies are read, and each already
    holds that list, so none is renewed and the record stays as it was."""
    _uploaded(kept, 1, timedelta(hours=1))
    kept.current = kept.copies["u0"]
    before = kept.state
    assert _keep(kept, relisted=False) == 0 and len(kept.reads) == 1
    assert kept.state is before


def test_a_turns_end_drops_a_mailbox_the_card_no_longer_names_or_with_no_copy_left(
    kept: _Kept,
) -> None:
    """Fails when the state keeps naming a mailbox whose uploaded copies no turn can renew,
    or reads them: one the card no longer names is dropped with no read, its copies left
    as they are, and one whose read finds no copy left is dropped. Nothing is read within
    the room an audit's moves keep, nor for a source no upload wrote to."""
    _uploaded(kept, 1, timedelta(hours=1))
    kept.card = set()
    assert _keep(kept) == 0 and kept.listed == [] and kept.renewed == []
    assert rules.UPLOADED_MAILBOXES_KEY not in kept.state and "u0" in kept.copies
    _uploaded(kept, 1, timedelta(hours=1))
    kept.card, kept.copies = {HELP}, {}
    assert _keep(kept) == 0 and len(kept.reads) == 1
    assert rules.UPLOADED_MAILBOXES_KEY not in kept.state
    _uploaded(kept, 1, timedelta(hours=1))
    kept.reads.clear()
    assert _keep(kept, left=-1) == 0
    kept.state = {}
    assert _keep(kept) == 0 and kept.reads == []
