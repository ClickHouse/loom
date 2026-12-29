"""A mail source is read per thread by its mailbox's delegates or members, every reader of
its namespace reads it only once its preview confirms that, and it keeps of each message
what its provider's terms allow: the member check a thread's list is held to, the list a
later upload is stored with and the copy it stores, the sender rules, the terms'
`outside_bodies`, the Terms line and the gate each new field waits for. The registry, the
turns and the documents are the worker ops' in memory."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from server.core import instances, leases, ttl_cache
from server.core.errors import BackendUnavailableError, LoomServerError, OverloadedError
from server.core.hashing import sha256_text
from server.identity.app import collection_readers
from server.identity.app.collection_readers import Readers
from server.knowledge.api.models_contract import TermsInput
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerCommitInput
from server.knowledge.api.models_sources import (
    KnowledgeSourceEntry,
    KnowledgeSourceInspectOutput,
    KnowledgeSourceWorkerAssignPreviewInput,
)
from server.knowledge.app import assigned_sources as assigned
from server.knowledge.app import (
    conformance,
    mail_access,
    mail_guard,
    mail_ingest,
    removal_audit,
    source_windows,
)
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import access_list, email_thread, rolling
from server.knowledge.domain import mail_guard as rules
from server.knowledge.domain import mail_ingest as mail_rules
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.contract_choice import CardContract, ContractChange
from server.knowledge.domain.email_thread import SenderRules
from server.knowledge.domain.mail_guard import MailConfig
from server.knowledge.domain.mail_ingest import MAIL_UPLOAD_KEY
from server.knowledge.domain.mail_upload import parse_eml
from server.knowledge.domain.source_contract import Terms, looser_terms, tighter_terms
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    SYNC_WORKER_ACTOR,
    mirror_uri_suffix,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as source_store
from server.settings import settings
from tests.unit import test_source_worker_ops as ops
from tests.unit._fleet import lowest_live
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_assigned_source import _body, _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_contract_choice import EVERY, _change, _contract, _refused
from tests.unit.test_email_thread_put import (
    HELP,
    RECORD,
    SALES,
    _admitted,
    _long,
    _Mail,
    _message,
    _thread,
)
from tests.unit.test_email_thread_put import heads as heads  # the fixture
from tests.unit.test_email_thread_put import maps as maps  # the fixture
from tests.unit.test_mail_guard import _caller, _mail_body, _person_facts, _Writes
from tests.unit.test_mail_guard import writes as writes  # the fixture
from tests.unit.test_revision_assign import CONTRACT, REVISION, _recorded, _seed
from tests.unit.test_source_worker_mirrored import _Mirrors
from tests.unit.test_source_worker_mirrored import mirror as mirror  # the fixture
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture
from tests.unit.test_source_worker_put_batch import _batch, _entry, _statuses
from tests.unit.test_source_worker_put_batch import lane as lane  # the fixture
from tests.unit.test_source_worker_put_batch import vectors as vectors  # the fixture

_FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "source_worker"
    / "tests"
    / "fixtures"
    / "members_sha256_cases.json"
)
A, B, C = "ana@example.com", "ben@example.com", "cy@example.com"
OUTSIDER = {"name": "Vic Vendor", "email": "vic@vendor.example"}


def _mirrored_src() -> Any:
    return SimpleNamespace(access=MIRRORED_ACCESS)


def _entries(*emails: str, complete: bool = True) -> dict[str, dict[str, Any]]:
    """The sync state's entry of HELP after a commit reported `emails` as its members."""
    entry = {
        "members_sha256": mail_access.members_sha256(emails) if complete else "",
        "members_n": len(emails),
        "complete": complete,
    }
    return {HELP: entry}


# ---- the member check ----


def test_the_members_hash_is_the_workers_on_the_shared_fixture() -> None:
    """Fails when the server hashes a member list otherwise than the worker: every thread
    of every mailbox would then answer `access_mismatch`."""
    cases = json.loads(_FIXTURE.read_text())["cases"]
    assert cases
    for case in cases:
        assert mail_access.members_sha256(case["emails"]) == case["members_sha256"], case


@pytest.mark.parametrize(
    ("entries", "access", "status"),
    [
        (_entries(A, B), AccessList(emails=(A, B)), ""),
        (_entries(A, B), AccessList(emails=(B.upper(), A)), ""),
        (_entries(A, B), AccessList(emails=(A, B, C)), "access_mismatch"),
        (_entries(A, B), AccessList(emails=(A,)), "access_mismatch"),
        (_entries(A, B), AccessList(emails=(A, B), groups=("eng@example.com",)), "access_mismatch"),
        (_entries(A, B), AccessList(emails=(A, B), anyone=True), "access_mismatch"),
        (_entries(A, B, complete=False), AccessList(emails=(A, B)), "mailbox_members_unknown"),
        ({}, AccessList(emails=(A, B)), "mailbox_members_unknown"),
    ],
)
def test_a_threads_list_is_admitted_only_when_it_hashes_to_its_mailboxs_report(
    entries: dict[str, Any], access: AccessList, status: str
) -> None:
    """Fails when a thread is written with a list other than its mailbox's delegates or
    members as the last complete report has them, or with a group, a domain or anyone."""
    assert mail_access.check_access(entries, HELP, access) == status


async def test_a_source_every_reader_reads_holds_no_list_to_a_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread of a source every reader of its namespace reads, which carries
    no list, is held to a member report it never has."""
    monkeypatch.setattr(mail_access, "mail_terms_state", lambda: _answer(True))
    src = cast(Any, SimpleNamespace(access=NAMESPACE_ACCESS))
    gate = mail_guard.ThreadGate(src, {}, lambda: _answer(Terms("allowed")), members=True)
    assert await gate.access_status(HELP, None) == ""
    gate = mail_guard.ThreadGate(
        _mirrored_src(), {}, lambda: _answer(Terms("allowed")), members=True
    )
    assert await gate.access_status(HELP, AccessList(emails=(A,))) == "mailbox_members_unknown"


async def test_a_turn_whose_claim_did_not_list_the_word_holds_no_list_to_a_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread of a worker that reports no member, past the gate, is held to a
    report it never sent, or when its put waits on a read of the live processes whose
    answer would change nothing."""

    async def unread() -> None:
        raise AssertionError("the live processes are read for a turn the check skips")

    monkeypatch.setattr(mail_access, "mail_terms_state", unread)
    gate = mail_guard.ThreadGate(
        _mirrored_src(), {}, lambda: _answer(Terms("allowed")), members=False
    )
    assert await gate.access_status(HELP, AccessList(emails=(A,))) == ""


async def _answer(value: Any) -> Any:
    return value


async def test_the_list_for_an_upload_is_the_newest_threads_while_the_report_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an upload is stored with a list its mailbox's report no longer names,
    or when the list is read with more than one row."""
    reads: list[tuple[str, ...]] = []
    held = {"access_json": access_list.to_json(AccessList(emails=(A, B)))}

    async def mailbox_access(org: str, home: str, source_id: str, mailbox: str) -> Any:
        reads.append((home, source_id, mailbox))
        return held["access_json"]

    monkeypatch.setattr(mail_access.store, "mailbox_access", mailbox_access)
    src = cast(Any, SimpleNamespace(org=ops.ORG, source_id="s-1", access=MIRRORED_ACCESS))
    found = await mail_access.list_for(src, "mirror", _entries(A, B), HELP)
    assert found is not None and found.emails == (A, B)
    assert reads == [("mirror", "s-1", HELP)]
    # The report changed: none until a thread with the new list is stored.
    assert await mail_access.list_for(src, "mirror", _entries(A), HELP) is None
    held["access_json"] = access_list.to_json(AccessList(emails=(A,)))
    assert (await mail_access.list_for(src, "mirror", _entries(A), HELP)) is not None
    # No report: none, and nothing is read.
    reads.clear()
    assert await mail_access.list_for(src, "mirror", {}, HELP) is None
    assert reads == []


async def test_the_newest_threads_list_is_one_row() -> None:
    seen: dict[str, Any] = {}

    class _Client:
        async def query_one(self, sql: str, *, params: Any) -> Any:
            seen.update(sql=sql, params=params)
            return None

    found = await source_store.mailbox_access(ops.ORG, "mirror", "s-1", HELP, ch=_Client())
    assert found is None
    assert seen["sql"].endswith("ORDER BY ingested_at DESC, version DESC LIMIT 1")
    assert "sha256" not in seen["sql"].lower()
    assert seen["params"]["mailbox"] == HELP


# ---- what a thread keeps of each message ----


def _composed(rules_: SenderRules, *messages: dict[str, Any]) -> email_thread.Thread:
    record = email_thread.parse(json.dumps({**RECORD, "messages": list(messages)}))
    return email_thread.compose(
        record, "conv-1", window_days=30, per_thread_max=100, senders=rules_
    )


_INSIDE = frozenset({"example.com"})
_ASK = {"name": "Ana Ruiz", "email": A}


def _senders(**over: Any) -> SenderRules:
    """Sender rules with each one stated: `example.com` inside, outside senders included,
    no exclusion, automated mail left out and attachment names listed; `over` replaces
    any of them."""
    stated: dict[str, Any] = {
        "inside": _INSIDE,
        "external": "include",
        "exclusions": frozenset(),
        "automated": "exclude",
        "attachment_names": True,
    }
    return SenderRules(**(stated | over))


@pytest.mark.parametrize(
    ("external", "kept", "omitted", "left_out"),
    [
        ("include", True, 0, 0),
        ("omit_bodies", False, 1, 0),
        ("exclude", False, 0, 1),
    ],
)
def test_an_outside_senders_message_is_kept_as_the_rule_says(
    external: Any, kept: bool, omitted: int, left_out: int
) -> None:
    """Fails when an outside sender's body is kept under `omit_bodies`, its turn kept under
    `exclude`, or an inside sender's message changed by either."""
    thread = _composed(
        _senders(external=external),
        _message(0, _ASK, "Shall we launch on Monday?"),
        _message(1, OUTSIDER, "Our quote is attached."),
    )
    text = thread.parts[0].composed.text
    assert "Shall we launch on Monday?" in text
    assert ("Our quote is attached." in text) is kept
    assert ("Vic Vendor" in text) is (external != "exclude")
    assert thread.parts[0].composed.omitted_n == omitted
    assert thread.external_left_out == left_out


def test_an_exclusion_drops_by_address_or_domain() -> None:
    thread = _composed(
        _senders(exclusions=frozenset({"@vendor.example", B})),
        _message(0, _ASK, "Shall we launch on Monday?"),
        _message(1, OUTSIDER, "Our quote is attached."),
        _message(2, {"name": "Ben Ode", "email": B}, "Monday works."),
    )
    text = thread.parts[0].composed.text
    assert "Our quote" not in text and "Monday works." not in text
    assert thread.excluded_left_out == 2 and thread.external_left_out == 0


def _top_posted(n: int, answer: str, quoted: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """A reply over a copy of `quoted` as a client writes it: a rule and the `From:` and
    `Sent:` lines above its body, with no quote mark."""
    copy = (
        f"{answer}\n\n________________________________\nFrom: {quoted['sender']['name']}\n"
        f"Sent: Sunday, February 1, 2026 09:00\n\n{quoted['body_text']}"
    )
    return _message(n, _ASK, copy, subject="Re: Launch plan", **fields)


@pytest.mark.parametrize("names_it", [True, False])
@pytest.mark.parametrize(
    "rules_",
    [
        _senders(external="exclude"),
        _senders(exclusions=frozenset({"@vendor.example"})),
    ],
    ids=["exclude", "exclusion"],
)
def test_a_reply_keeps_none_of_the_text_of_a_message_left_out(
    rules_: SenderRules, names_it: bool
) -> None:
    """Fails when a reply to a message the sender rules leave out keeps that message's
    body, whether it names the message it answers or only follows it: the rule that
    leaves a sender out would store more of their text than `omit_bodies` does."""
    vendor = _message(0, OUTSIDER, "Our price is 42 per seat.")
    fields = {"in_reply_to": vendor["message_id"]} if names_it else {}
    thread = _composed(rules_, vendor, _top_posted(1, "Agreed.", vendor, **fields))
    text = thread.parts[0].composed.text
    assert "Our price" not in text and "Vic Vendor" not in text
    assert text.endswith("wrote at 2026-02-01T09:01:00Z:\nAgreed.")
    assert len(thread.parts[0].composed.turns) == 1


def test_a_domain_matches_in_either_spelling() -> None:
    """Fails when an exclusion or a verified domain spelled as an A-label misses a sender
    whose address spells it as a U-label, or the other way round: the excluded message
    would be kept, and an inside sender read as outside."""
    exclusions = rules.sender_exclusions_of(["@Bücher.Example.", "BEN@XN--BCHER-KVA.example"])
    assert exclusions == ("@xn--bcher-kva.example", "ben@xn--bcher-kva.example")
    vendor = {"name": "Vic Vendor", "email": "vic@bücher.example"}
    thread = _composed(
        _senders(exclusions=frozenset(exclusions)),
        _message(0, _ASK, "Shall we launch on Monday?"),
        _message(1, vendor, "Our quote is attached."),
    )
    assert "Our quote" not in thread.parts[0].composed.text and thread.excluded_left_out == 1
    inside = _senders(inside=frozenset({"xn--bcher-kva.example"}), external="exclude")
    thread = _composed(inside, _message(0, vendor, "Our quote is attached."))
    assert "Our quote is attached." in thread.parts[0].composed.text


@pytest.mark.parametrize("entry", ["@localhost", "nobody", "a b@example.com", "@"])
def test_an_exclusion_that_names_no_domain_is_refused(entry: str) -> None:
    with pytest.raises(LoomServerError) as refused:
        rules.sender_exclusions_of([entry])
    assert refused.value.extra["reason"] == "sender_exclusions"


async def test_verified_domains_are_read_in_one_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a domain the router keeps in another spelling than a sender's address
    reads that sender as outside."""

    async def domains(org: str) -> list[dict[str, Any]]:
        return [{"domain": "Bücher.Example."}, {"domain": ""}, {"domain": "example.com"}]

    monkeypatch.setattr(mail_access.identity_index, "on", lambda: True)
    monkeypatch.setattr(mail_access.identity_index, "domains", domains)
    ttl_cache.clear_all()
    found = await mail_access.inside_domains(ops.ORG)
    assert found == frozenset({"xn--bcher-kva.example", "example.com"})


def test_attachment_names_off_lists_no_attachment() -> None:
    message = _message(0, _ASK, "The plan.", attachments=[{"name": "plan.pdf", "bytes": 2048}])
    shown = _composed(_senders(), message).parts[0].composed.text
    hidden = _composed(_senders(attachment_names=False), message)
    assert "plan.pdf" in shown and "plan.pdf" not in hidden.parts[0].composed.text


@pytest.mark.parametrize(
    ("declared", "admin", "effective"),
    [
        (Terms("allowed", outside_bodies="deny"), None, "omit_bodies"),
        (Terms("allowed"), None, "omit_bodies"),
        (None, None, "omit_bodies"),
        (Terms("allowed", outside_bodies="allow"), None, "include"),
        (
            Terms("allowed", outside_bodies="allow"),
            Terms("allowed", outside_bodies="deny"),
            "omit_bodies",
        ),
        (Terms("allowed", outside_bodies="allow"), Terms("bounded", 7), "include"),
    ],
)
async def test_include_keeps_outside_bodies_only_where_the_terms_allow_them(
    monkeypatch: pytest.MonkeyPatch, declared: Terms | None, admin: Terms | None, effective: str
) -> None:
    """Fails when `include` keeps an outside sender's body under terms that deny it or do
    not say, or before the declared terms are stored, or when the answer's
    `external_senders_effective` says otherwise than the rule applied."""

    async def inside_domains(org: str) -> frozenset[str]:
        return _INSIDE

    monkeypatch.setattr(mail_access, "inside_domains", inside_domains)
    config = MailConfig(rules.SHAPE, (HELP,))
    terms = conformance.terms_in_force(declared, admin)
    senders = await mail_access.sender_rules(ops.ORG, config, terms)
    assert senders.external == effective
    thread = _composed(senders, _message(0, OUTSIDER, "Our quote is attached."))
    assert ("Our quote is attached." in thread.parts[0].composed.text) is (effective == "include")
    answer = mail_access.terms_answer(config, declared, admin, mirrored=False)
    assert answer["external_senders_effective"] == effective


async def test_unread_org_domains_refuse_the_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an unread domain list answers any set of domains, which would compose
    a thread as if its inside senders were outside, or when every put asks a router that
    did not answer again."""
    asked: list[str] = []

    async def failing(org: str) -> Any:
        asked.append(org)
        raise ConnectionError("down")

    monkeypatch.setattr(mail_access.identity_index, "on", lambda: True)
    monkeypatch.setattr(mail_access.identity_index, "domains", failing)
    ttl_cache.clear_all()
    for _ in range(2):
        with pytest.raises(BackendUnavailableError) as refused:
            await mail_access.inside_domains(ops.ORG)
        assert refused.value.message == mail_access.DOMAINS_UNREAD
    assert asked == [ops.ORG]
    # A deployment with no cell router verifies no domain: every sender is outside.
    monkeypatch.setattr(mail_access.identity_index, "on", lambda: False)
    ttl_cache.clear_all()
    assert await mail_access.inside_domains(ops.ORG) == frozenset()
    assert asked == [ops.ORG]


def test_a_thread_put_while_its_orgs_domains_are_unread_leaves_its_copy_as_stored(
    world: ops._World,
    library: ops._Library,
    heads: None,
    maps: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread put while the router does not answer for the org's verified
    domains is composed as if every sender were outside: under `exclude` every message
    and part would be left out and the copy written at the listed revision, which the
    worker never sends again while the thread is unchanged upstream."""
    src = world.assign()
    box = _Mail(monkeypatch, HELP)
    box.mail = MailConfig(rules.SHAPE, (HELP,), external_senders="exclude").as_json()
    _open(world)
    monkeypatch.setattr(settings, "knowledge_mail_messages_per_thread_max", 10)
    router = {"answers": True}

    async def domains(org: str) -> list[dict[str, Any]]:
        if not router["answers"]:
            raise ConnectionError("down")
        return [{"domain": "example.com"}]

    monkeypatch.setattr(mail_access.identity_index, "on", lambda: True)
    monkeypatch.setattr(mail_access.identity_index, "domains", domains)
    claim = _admitted(world, HELP)
    assert ops._put(claim, _thread(_long(23), "conv-2")).status == "stored"
    held = {uri: dict(library.docs[uri]) for uri in library.copies(src.source_id)}
    assert len(held) == 3
    router["answers"] = False
    ttl_cache.clear_all()  # the domains this process keeps
    writes = library.writes
    with pytest.raises(BackendUnavailableError):
        ops._put(claim, _thread(_long(25), "conv-2", revision="r2"))
    assert {uri: library.docs[uri] for uri in library.copies(src.source_id)} == held
    assert library.writes == writes


def test_a_put_and_a_batch_entry_while_the_orgs_domains_are_unread_wait_out_the_failure(
    world: ops._World, lane: ops._Library, heads: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread refused because the router did not answer for the org's
    verified domains does not name that cause, or asks for a shorter wait than the process
    keeps the failure, so the worker's resend is refused again: a put answers 503, a
    batch entry `failed` with the same code, reason and wait."""
    world.assign()
    _Mail(monkeypatch, HELP)
    _open(world)
    asked: list[str] = []

    async def domains(org: str) -> list[dict[str, Any]]:
        asked.append(org)
        raise ConnectionError("down")

    monkeypatch.setattr(mail_access.identity_index, "on", lambda: True)
    monkeypatch.setattr(mail_access.identity_index, "domains", domains)
    claim = _admitted(world, HELP)
    with pytest.raises(BackendUnavailableError) as refused:
        ops._put(claim, _thread())
    wait = mail_access.DOMAINS_RETRY_S
    assert (refused.value.extra["reason"], refused.value.extra["retry_after_s"]) == (
        "mail_domains_unread",
        wait,
    )
    answer = _batch(claim, _thread(document_id="conv-3"))
    assert [(r.status, r.error_code, r.reason, r.retry_after_s) for r in answer.results] == [
        ("failed", BackendUnavailableError.code, "mail_domains_unread", wait)
    ]
    assert asked == [ops.ORG]  # the batch met the failure the put left
    assert not lane.docs


# ---- the terms' outside_bodies ----


@pytest.mark.parametrize(
    ("spec", "admin", "tighter"),
    [
        ("deny", None, "deny"),
        ("allow", "deny", "deny"),
        ("deny", "allow", "deny"),
        (None, "allow", None),
        ("allow", None, "allow"),
        (None, None, None),
    ],
)
def test_outside_bodies_tighten_to_deny_and_allow_comes_from_the_spec(
    spec: Any, admin: Any, tighter: Any
) -> None:
    merged = tighter_terms(
        Terms("allowed", outside_bodies=spec), Terms("allowed", outside_bodies=admin)
    )
    assert merged.outside_bodies == tighter


def test_an_admin_may_deny_outside_bodies_and_never_allow_them() -> None:
    """Fails when an admin's `allow` over a spec that denies outside bodies, or leaves
    them unstated, is kept, or an admin's deny, or terms that leave them out, refused."""
    for spec in ("deny", None):
        contract = _contract(EVERY, terms=Terms("allowed", outside_bodies=spec))
        refused = _refused(contract, ContractChange(terms=Terms("allowed", outside_bodies="allow")))
        assert refused.reason == "terms_looser"
        assert "outside senders' bodies" in str(refused)
    allows = _contract(EVERY, terms=Terms("allowed", outside_bodies="allow"))
    kept = _change(allows, ContractChange(terms=Terms("allowed", outside_bodies="deny")))
    assert kept.terms is not None and kept.terms.outside_bodies == "deny"
    denies = _contract(EVERY, terms=Terms("bounded", 30, outside_bodies="deny"))
    kept = _change(denies, ContractChange(terms=Terms("bounded", 7)))
    assert kept.terms is not None
    assert tighter_terms(denies.terms, kept.terms).outside_bodies == "deny"
    assert not looser_terms(denies.terms, Terms("bounded", 7))


def test_the_wire_terms_carry_outside_bodies() -> None:
    sent = TermsInput(storage="bounded", bounded_days=7, outside_bodies="deny")
    assert sent.terms() == Terms("bounded", 7, outside_bodies="deny")


# ---- the rolling window of a worker-fed source ----


def test_terms_that_bound_copies_make_a_worker_fed_source_roll(world: ops._World) -> None:
    """Fails when a worker-fed source under terms bounded to 7 days keeps its copies past
    them, under the spec's terms or the admin's, or one under terms with no bound is
    rolling."""
    src = world.assign()
    assert rolling.rolling_of(src) is None
    week = rolling.Rolling(7, True, worker_fed=True)
    assert source_windows.window(src, {}, CardContract(terms=Terms("bounded", 7))) == week
    assert source_windows.window(src, {}, CardContract()) is None
    declared = {
        conformance.CONTRACT_KEY: {
            "digest": conformance.spec_digest(src),
            "contract": {"terms": {"storage": "bounded", "bounded_days": 7}},
        }
    }
    assert source_windows.window(src, declared, CardContract()) == week


# ---- the Terms line ----


@pytest.mark.parametrize(
    ("declared", "admin", "line"),
    [
        (None, None, "Terms: known after the worker's first pass"),
        (
            None,
            Terms("bounded", 7),
            "At most 7 days (your limit); the provider's terms are known after the worker's "
            "first pass",
        ),
        (
            None,
            Terms("allowed", outside_bodies="deny"),
            "Terms: known after the worker's first pass. Outside senders' bodies are not "
            "stored (your limit)",
        ),
        (
            None,
            Terms("bounded", 7, outside_bodies="deny"),
            "At most 7 days (your limit); the provider's terms are known after the worker's "
            "first pass. Outside senders' bodies are not stored (your limit)",
        ),
        (
            Terms("bounded", 7, outside_bodies="allow"),
            None,
            "Copies kept 7 days under the provider's terms; mined decisions purge with them",
        ),
        (
            Terms("bounded", 30, outside_bodies="allow"),
            Terms("bounded", 7),
            "Copies kept 7 days (your limit); mined decisions purge with them",
        ),
        (Terms("allowed", outside_bodies="allow"), None, "No terms limit"),
        (
            Terms("bounded", 7, outside_bodies="deny"),
            None,
            "Copies kept 7 days under the provider's terms; mined decisions purge with them. "
            "Outside senders' bodies are not stored under the provider's terms",
        ),
        (
            Terms("allowed", outside_bodies="allow"),
            Terms("allowed", outside_bodies="deny"),
            "No terms limit. Outside senders' bodies are not stored (your limit)",
        ),
        (
            Terms("allowed"),
            None,
            "No terms limit. Outside senders' bodies are not stored: the worker's spec does "
            "not say the provider's terms allow them",
        ),
    ],
)
def test_the_terms_line_names_whose_limit_it_is(
    declared: Terms | None, admin: Terms | None, line: str
) -> None:
    assert rules.terms_line(declared, admin, mirrored=False) == line


@pytest.mark.parametrize(
    ("declared", "admin", "line"),
    [
        (
            Terms("bounded", 7, outside_bodies="allow"),
            None,
            "Copies kept 7 days under the provider's terms; no decisions are mined from them",
        ),
        (
            Terms("bounded", 30, outside_bodies="allow"),
            Terms("bounded", 7),
            "Copies kept 7 days (your limit); no decisions are mined from them",
        ),
        (
            Terms("bounded", 7, outside_bodies="deny"),
            None,
            "Copies kept 7 days under the provider's terms; no decisions are mined from them. "
            "Outside senders' bodies are not stored under the provider's terms",
        ),
        (Terms("allowed", outside_bodies="allow"), None, "No terms limit"),
        (
            None,
            Terms("bounded", 7),
            "At most 7 days (your limit); the provider's terms are known after the worker's "
            "first pass",
        ),
    ],
)
def test_a_mirrored_sources_rolling_line_says_no_decisions_are_mined(
    declared: Terms | None, admin: Terms | None, line: str
) -> None:
    """Fails when a mirrored source's rolling line says mined decisions purge with its
    copies: under a window it mines nothing (`mining.window_refuses`), so no decision is
    mined from the copies the line speaks of."""
    assert rules.terms_line(declared, admin, mirrored=True) == line


def _readers(monkeypatch: pytest.MonkeyPatch, *people: str) -> list[str]:
    """The people the namespace's grants admit (`collection_readers.readers`), whom a
    preview of a source every reader of the namespace reads counts; the namespace of each
    read."""
    reads: list[str] = []

    async def readers(org: str, namespace: str, **_: Any) -> Readers:
        reads.append(namespace)
        return Readers(frozenset(people))

    monkeypatch.setattr(collection_readers, "readers", readers)
    return reads


async def test_the_preview_answers_the_terms_line_and_a_new_mail_source_reads_per_thread(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the preview leaves out the Terms line or words it under other terms than
    the call sends, or a new mail source sent with no `access` is read by every reader."""
    _person_facts(monkeypatch)
    _readers(monkeypatch, "ada@example.com")
    body = _mail_body(mailboxes=[HELP]).model_dump(exclude_unset=True)
    with _caller(person=False):
        out = await assigned.handle_knowledge_source_worker_assign_preview(
            KnowledgeSourceWorkerAssignPreviewInput(**body)
        )
        assert out.mail_terms_line == "Terms: known after the worker's first pass"
        limited = await assigned.handle_knowledge_source_worker_assign_preview(
            KnowledgeSourceWorkerAssignPreviewInput(
                **body, terms={"storage": "bounded", "bounded_days": 7}
            )
        )
        assert limited.mail_terms_line == rules.TERMS_ADMIN_ONLY.format(days=7)
        assert limited.external_senders_effective == "omit_bodies"
        saved = await assigned.handle_knowledge_source_worker_assign(_mail_body(mailboxes=[HELP]))
    assert saved.mail_terms_line == "Terms: known after the worker's first pass"
    assert registry.rows["notes"].access == MIRRORED_ACCESS


async def test_an_approval_answers_the_terms_line_of_the_revision_it_approves(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an assignment that approves a revision of a mail source's spec, or its
    preview, words the Terms line and the outside senders' rule from the replaced spec's
    terms while the same answer's contract carries the revision's."""
    _person_facts(monkeypatch)
    _readers(monkeypatch, "ada@example.com")
    allow = {"storage": "allowed", "outside_bodies": "allow"}
    approving = _mail_body(mailboxes=[HELP], profile_digest=REVISION)
    with _caller(person=False):
        assert (
            await assigned.handle_knowledge_source_worker_assign(_mail_body(mailboxes=[HELP]))
        ).created
        _seed(registry, _recorded(contract={**CONTRACT, "terms": allow}))
        preview = await assigned.handle_knowledge_source_worker_assign_preview(
            KnowledgeSourceWorkerAssignPreviewInput(**approving.model_dump(exclude_unset=True))
        )
        saved = await assigned.handle_knowledge_source_worker_assign(approving)
    for answer in (preview, saved):
        assert answer.mail_terms_line == "No terms limit"
        assert answer.external_senders_effective == "include"
    assert saved.contract is not None and saved.contract.terms.outside_bodies == "allow"


async def test_a_mirrored_assignment_under_bounded_terms_answers_that_it_mines_nothing(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an assignment of a mirrored mail source, or its preview, answers that
    mined decisions purge with its copies under terms that bound them: a window keeps it
    from being mined."""
    _person_facts(monkeypatch)
    _readers(monkeypatch, "ada@example.com")
    bounded = {"storage": "bounded", "bounded_days": 7, "outside_bodies": "allow"}
    approving = _mail_body(mailboxes=[HELP], profile_digest=REVISION)
    with _caller(person=False):
        assert (
            await assigned.handle_knowledge_source_worker_assign(_mail_body(mailboxes=[HELP]))
        ).created
        _seed(registry, _recorded(contract={**CONTRACT, "terms": bounded}))
        preview = await assigned.handle_knowledge_source_worker_assign_preview(
            KnowledgeSourceWorkerAssignPreviewInput(**approving.model_dump(exclude_unset=True))
        )
        saved = await assigned.handle_knowledge_source_worker_assign(approving)
    assert registry.rows["notes"].access == MIRRORED_ACCESS
    for answer in (preview, saved):
        assert answer.mail_terms_line == rules.TERMS_ROLLING_MIRRORED_PROVIDER.format(days=7)


async def test_every_reader_reads_a_new_mail_source_only_once_its_preview_confirms_it(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a new mail source is made readable by every reader of the namespace
    without the hash of the preview that showed who that is, or with a stale one, or when
    its preview reads the namespace's readers more than once."""
    _person_facts(monkeypatch)
    reads = _readers(monkeypatch, "ada@example.com")
    grants = [("ada@example.com", "reader")]

    async def namespace_grants(org: str, namespace: str) -> list[tuple[str, str]]:
        return list(grants)

    monkeypatch.setattr(assigned.direct_roles, "namespace_grants", namespace_grants)
    wide = _mail_body(mailboxes=[HELP], access="namespace")
    with _caller(person=False):
        with pytest.raises(LoomServerError) as refused:
            await assigned.handle_knowledge_source_worker_assign(wide)
        assert refused.value.to_detail()["reason"] == "preview_required"
        assert registry.written == []
        reads.clear()
        preview = await assigned.handle_knowledge_source_worker_assign_preview(
            KnowledgeSourceWorkerAssignPreviewInput(**wide.model_dump(exclude_unset=True))
        )
        assert preview.readers == 1 and preview.preview_sha256
        # Its readers and its acknowledgement's count come from one read.
        assert preview.exposure is not None and len(reads) == 1
        grants.append(("bo@example.com", "reader"))
        stale = wide.model_copy(update={"preview_sha256": preview.preview_sha256})
        with pytest.raises(LoomServerError) as changed:
            await assigned.handle_knowledge_source_worker_assign(stale)
        assert changed.value.to_detail()["reason"] == "preview_changed"
        again = await assigned.handle_knowledge_source_worker_assign_preview(
            KnowledgeSourceWorkerAssignPreviewInput(**wide.model_dump(exclude_unset=True))
        )
        # The hash covers what the preview showed: another mailbox or sender rule is
        # another call.
        sha = {"preview_sha256": again.preview_sha256}
        for other in (
            _mail_body(mailboxes=[HELP, "sales@example.com"], access="namespace", **sha),
            _mail_body(mailboxes=[HELP], access="namespace", external_senders="exclude", **sha),
        ):
            with pytest.raises(LoomServerError) as changed:
                await assigned.handle_knowledge_source_worker_assign(other)
            assert changed.value.to_detail()["reason"] == "preview_changed"
        confirmed = wide.model_copy(update=sha)
        assert (await assigned.handle_knowledge_source_worker_assign(confirmed)).created
    assert registry.rows["notes"].access == NAMESPACE_ACCESS


@pytest.mark.parametrize("access", [None, "namespace"])
async def test_a_namespace_source_made_a_mail_source_is_confirmed_as_a_new_one_is(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch, access: str | None
) -> None:
    """Fails when a held source every reader of the namespace reads becomes a mail source,
    sent `access: namespace` or with `access` left out, without the hash of the preview
    that showed who then reads its threads, or when a mail source held so is asked for one
    again."""
    _person_facts(monkeypatch)
    _readers(monkeypatch, "ada@example.com")

    async def namespace_grants(org: str, namespace: str) -> list[tuple[str, str]]:
        return [("ada@example.com", "reader")]

    monkeypatch.setattr(assigned.direct_roles, "namespace_grants", namespace_grants)
    mail = _mail_body(mailboxes=[HELP], **({} if access is None else {"access": access}))
    with _caller(person=False):
        assert (await assigned.handle_knowledge_source_worker_assign(_body())).created
        with pytest.raises(LoomServerError) as refused:
            await assigned.handle_knowledge_source_worker_assign(mail)
        assert refused.value.to_detail()["reason"] == "preview_required"
        assert writes.cards == []
        preview = await assigned.handle_knowledge_source_worker_assign_preview(
            KnowledgeSourceWorkerAssignPreviewInput(**mail.model_dump(exclude_unset=True))
        )
        assert not preview.created and preview.switch == ""
        assert preview.readers == 1 and preview.preview_sha256
        confirmed = mail.model_copy(update={"preview_sha256": preview.preview_sha256})
        await assigned.handle_knowledge_source_worker_assign(confirmed)
        (card,) = writes.cards
        assert rules.mail_config(card["mail"]) is not None

        async def cards(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
            return {tuple(k): {**catalog_store.CARD_DEFAULTS, **card} for k in keys}

        monkeypatch.setattr(catalog_store, "read_cards", cards)
        # A mail source already: sent again, it is taken with no hash.
        assert not (await assigned.handle_knowledge_source_worker_assign(mail)).created
    assert registry.rows["notes"].access == NAMESPACE_ACCESS


async def test_a_mail_sources_exposure_shows_each_mailbox_with_its_members_and_threads(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when what a mail source every reader reads exposes leaves out a mailbox it
    names, shows a member count from a listing its worker did not finish or none from one
    it did, leaves a thread it holds from a mailbox it no longer names out of its count, or
    counts threads for a source being added or one read per thread."""
    _person_facts(monkeypatch)
    with _caller(person=False):
        assert (await assigned.handle_knowledge_source_worker_assign(_body())).created
    src = registry.rows["notes"]
    assert src.access == NAMESPACE_ACCESS
    listed = {"members_sha256": "a" * 64, "members_n": 12, "complete": True}
    partial = {"members_sha256": "", "members_n": 3, "complete": False}
    detail = {mail_guard.STATE_KEY: {HELP: listed, SALES: partial}}
    registry.states["notes"] = {"state_value": "", "detail": json.dumps(detail)}
    registry.threads = {HELP: 30, "old@example.com": 2}
    found = await mail_access.exposure(src, (HELP, SALES), adding=False)
    assert [(r.id, r.kind, r.members, r.items) for r in found.roots] == [
        (HELP, "mailbox", 12, 30),
        (SALES, "mailbox", None, 0),
    ]
    assert (found.other, found.counted) == (2, 32)
    for uncounted in (
        await mail_access.exposure(src, (HELP, SALES), adding=True),
        await mail_access.exposure(
            replace(src, access=MIRRORED_ACCESS), (HELP, SALES), adding=False
        ),
    ):
        assert [(r.id, r.members, r.items) for r in uncounted.roots] == [
            (HELP, 12, None),
            (SALES, None, None),
        ]


async def test_a_deployment_with_no_mirrored_source_refuses_a_mail_source_sent_without_access(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    _person_facts(monkeypatch)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    with _caller(person=False), pytest.raises(LoomServerError) as refused:
        await assigned.handle_knowledge_source_worker_assign(_mail_body(mailboxes=[HELP]))
    assert refused.value.to_detail()["reason"] == "mirrored_sources_off"
    assert "a mail source, read per thread" in str(refused.value)
    assert registry.written == []


async def test_the_entry_carries_the_terms_line_and_the_stored_sender_fields_to_an_admin(
    world: ops._World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when list or inspect leaves out the Terms line, or the sender fields as the
    card stores them: an update's `sender_exclusions` replaces the whole list, so an admin
    reads it before adding one."""
    src = world.assign()
    box = _Mail(monkeypatch, HELP)
    box.mail = MailConfig(
        rules.SHAPE, (HELP,), sender_exclusions=("@vendor.example", B), attachment_names="off"
    ).as_json()

    class _Admin:
        async def admin(self, _src: Any) -> bool:
            return True

    entry = KnowledgeSourceEntry.model_construct()
    admin: Any = _Admin()
    cards = await source_ops._mail_cards([src], admin, set(), op="knowledge.source.list")
    await source_ops._fill_mailboxes([src], [entry], {}, admin, cards, {})
    assert entry.mail_terms_line == "Terms: known after the worker's first pass"
    assert entry.external_senders_effective == "omit_bodies"
    stored = {
        "external_senders": "include",
        "sender_exclusions": ["@vendor.example", B],
        "automated_senders": "exclude",
        "attachment_names": "off",
    }
    assert {f: getattr(entry, f) for f in stored} == stored
    assert set(stored) <= set(KnowledgeSourceInspectOutput.model_fields)


@pytest.mark.parametrize(
    ("access", "line"),
    [
        (NAMESPACE_ACCESS, rules.TERMS_ROLLING_PROVIDER.format(days=7)),
        (MIRRORED_ACCESS, rules.TERMS_ROLLING_MIRRORED_PROVIDER.format(days=7)),
    ],
)
async def test_the_entrys_rolling_line_says_what_becomes_of_the_mined_decisions(
    world: ops._World, monkeypatch: pytest.MonkeyPatch, access: str, line: str
) -> None:
    """Fails when list or inspect words a rolling mail source's Terms line by another
    access than the source's: the decisions a namespace source mines purge with its
    copies, and a mirrored one mines none under a window, so none purge with them."""
    src = replace(world.assign(), access=access)
    _Mail(monkeypatch, HELP)

    class _Admin:
        async def admin(self, _src: Any) -> bool:
            return True

    bounded = {"storage": "bounded", "bounded_days": 7, "outside_bodies": "allow"}
    declared = {"digest": conformance.spec_digest(src), "contract": {"terms": bounded}}
    states = {src.name: {"detail": json.dumps({conformance.CONTRACT_KEY: declared})}}
    entry = KnowledgeSourceEntry.model_construct()
    admin: Any = _Admin()
    cards = await source_ops._mail_cards([src], admin, set(), op="knowledge.source.list")
    await source_ops._fill_mailboxes([src], [entry], states, admin, cards, {})
    assert entry.mail_terms_line == line


# ---- the gate ----


@pytest.mark.parametrize(
    ("lowest", "open_"),
    [(None, False), (rules.MAIL_TERMS_MIGRATION - 1, False), (rules.MAIL_TERMS_MIGRATION, True)],
)
async def test_mail_terms_open_only_once_every_process_runs_the_gate(
    monkeypatch: pytest.MonkeyPatch, lowest: int | None, open_: bool
) -> None:
    """Fails when an unread fleet, or one with a process below the gate, reads as open."""
    monkeypatch.setattr(instances, "get_client", lambda: None)
    lowest_live(monkeypatch, lowest)
    assert await mail_access.mail_terms_open() is open_


def test_the_claim_lists_mail_terms_only_past_the_gate(world: ops._World) -> None:
    world.assign()
    world.fleet.update({rules.MAIL_SOURCES_MIGRATION, email_thread.EMAIL_THREAD_SHAPE_MIGRATION})
    ttl_cache.clear_all()
    claim = ops._claim()
    assert mail_access.FEATURE not in claim.server_features
    ops._done(claim.claim)
    world.fleet.add(rules.MAIL_TERMS_MIGRATION)
    ttl_cache.clear_all()
    world.now += timedelta(days=1)
    assert mail_access.FEATURE in ops._claim().server_features


@pytest.mark.parametrize(
    "sent",
    [
        {"external_senders": "exclude"},
        {"sender_exclusions": ["@example.org"]},
        {"automated_senders": "include"},
        {"attachment_names": "off"},
    ],
)
async def test_each_sender_field_waits_for_every_process_to_read_it(
    registry: _Registry, writes: _Writes, monkeypatch: pytest.MonkeyPatch, sent: dict[str, Any]
) -> None:
    _person_facts(monkeypatch)
    registry.fleet_behind = {rules.MAIL_TERMS_MIGRATION}
    with _caller(person=False), pytest.raises(OverloadedError) as refused:
        await assigned.handle_knowledge_source_worker_assign(_mail_body(mailboxes=[HELP], **sent))
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert registry.written == [] and writes.order == []
    # The mail fields alone are taken below the gate.
    with _caller(person=False):
        assert (
            await assigned.handle_knowledge_source_worker_assign(_mail_body(mailboxes=[HELP]))
        ).created


async def test_terms_that_state_outside_bodies_wait_for_every_process(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry.fleet_behind = {rules.MAIL_TERMS_MIGRATION}
    await mail_guard.require_terms_fleet(TermsInput(storage="allowed"))
    with pytest.raises(OverloadedError) as refused:
        await mail_guard.require_terms_fleet(TermsInput(storage="allowed", outside_bodies="deny"))
    assert refused.value.extra["reason"] == "rollout_incomplete"


def test_the_commit_takes_a_member_report_of_hashes_only() -> None:
    commit = KnowledgeSourceWorkerCommitInput(
        org=ops.ORG,
        namespace=ops.HOME,
        name="notes",
        claim="c",
        seq=1,
        mailbox_members=[
            {"address": HELP, "members_sha256": "a" * 64, "members_n": 2, "complete": True}
        ],
    )
    assert commit.mailbox_members is not None
    assert set(commit.mailbox_members[0].model_dump()) == {
        "address",
        "members_sha256",
        "members_n",
        "complete",
    }


# ---- two passes over a removed delegate, on the server ----


def _open(world: ops._World) -> None:
    world.fleet.update(
        {
            rules.MAIL_SOURCES_MIGRATION,
            email_thread.EMAIL_THREAD_SHAPE_MIGRATION,
            rules.MAIL_TERMS_MIGRATION,
        }
    )
    instances._fleet.clear()
    ttl_cache.clear_all()


# A claim of this build's worker, which lists the word the member check waits for.
_MEMBERS = {"features": [mail_access.MEMBERS_FEATURE]}
_EVIDENCE = [{"address": HELP, "type": "shared", "credential_scope": "mailboxes"}]


def _reported(world: ops._World, *members: str, complete: bool = True, claim: str = "") -> str:
    """The claim of the turn after `claim` (a new turn's when '') whose last commit
    reported HELP's evidence and its members as `members`, each claim this build's
    worker's."""
    report = {
        "address": HELP,
        "members_sha256": mail_access.members_sha256(members) if complete else "",
        "members_n": len(members),
        "complete": complete,
    }
    ops._done(
        claim or ops._claim(**_MEMBERS).claim, mailbox_evidence=_EVIDENCE, mailbox_members=[report]
    )
    world.now += timedelta(days=1)
    return ops._claim(**_MEMBERS).claim


def _access(world: ops._World, *emails: str, **fields: Any) -> dict[str, Any]:
    return {
        "emails": list(emails),
        "checked_at": (world.now - timedelta(minutes=1)).isoformat(),
        **fields,
    }


@pytest.fixture
def inside(monkeypatch: pytest.MonkeyPatch) -> None:
    async def inside_domains(org: str) -> frozenset[str]:
        return _INSIDE

    monkeypatch.setattr(mail_access, "inside_domains", inside_domains)


def test_a_removed_delegate_stops_reading_a_thread_once_the_next_report_names_the_list(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    heads: None,
    maps: Any,
    inside: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread is written with a list its mailbox's report does not name, when
    a refused put changes the stored list, or when the list the next report names is not
    taken: b must stop reading T once the worker reported [a]."""
    src = world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    _Mail(monkeypatch, HELP)
    _open(world)
    uri = assigned_uri(src.source_id, "conv-1") + mirror_uri_suffix(src.source_id)
    claim = _reported(world, A, B)
    assert ops._put(claim, _thread(access=_access(world, A, B))).status == "stored"
    assert access_list.from_json(library.docs[uri]["access_json"]).emails == (A, B)
    longer = {
        **RECORD,
        "messages": [*RECORD["messages"], _message(3, {"name": "Ana", "email": A}, "Done.")],
    }
    # Pass N: the worker lists [a] and sends T with it, checked against the [a, b] report.
    answer = ops._put(claim, _thread(longer, revision="r2", access=_access(world, A)))
    assert answer.status == "access_mismatch"
    assert access_list.from_json(library.docs[uri]["access_json"]).emails == (A, B)
    for refused, status in (
        (_access(world, A, B, C), "access_mismatch"),
        (_access(world, A, B, groups=["eng@example.com"]), "access_mismatch"),
        (None, "access_missing"),
    ):
        fields = {} if refused is None else {"access": refused}
        assert ops._put(claim, _thread(longer, revision="r2", **fields)).status == status
    # Pass N+1: the commit of pass N reported [a]; the same put is written.
    claim = _reported(world, A, claim=claim)
    answer = ops._put(claim, _thread(longer, revision="r2", access=_access(world, A)))
    assert answer.status == "stored"
    assert access_list.from_json(library.docs[uri]["access_json"]).emails == (A,)
    # No member address is in the source's sync state.
    state = json.dumps(world.states["notes"])
    assert A not in state and B not in state


def test_an_incomplete_listing_writes_no_thread(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    heads: None,
    maps: Any,
    inside: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    _Mail(monkeypatch, HELP)
    _open(world)
    claim = _reported(world, A, B, complete=False)
    answer = ops._put(claim, _thread(access=_access(world, A, B)))
    assert answer.status == "mailbox_members_unknown"
    assert not [u for u in library.docs if src.source_id in u]


def test_a_mirrored_source_whose_worker_reports_no_evidence_stores_no_thread(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    heads: None,
    maps: Any,
    inside: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a thread of a mail source whose worker reads neither a mailbox's
    evidence nor its members, as a table or push profile does, is stored, or answered a
    member status: its mailbox stays pending at every pass, whatever its access."""
    src = world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    _Mail(monkeypatch, HELP)
    _open(world)
    claim = ops._claim().claim
    for _ in range(2):
        answer = ops._put(claim, _thread(access=_access(world, A, B)))
        assert (answer.status, answer.reason) == ("mailbox_refused", "mailbox_pending")
        ops._done(claim)  # no evidence and no member report
        world.now += timedelta(days=1)
        claim = ops._claim().claim
    assert not [u for u in library.docs if src.source_id in u]


def test_a_mirrored_thread_put_while_the_fleet_is_unread_is_refused_never_written_unchecked(
    world: ops._World,
    lane: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    heads: None,
    maps: Any,
    inside: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mirrored source's thread is written without the member check while
    the live processes cannot be read, which decides whether the check applies: a list
    the report does not name would be stored, and its readers read the thread."""
    world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    _Mail(monkeypatch, HELP)
    _open(world)
    claim = _reported(world, A, B)
    cached = instances.fleet_state_cached

    async def unread(migration: int) -> bool | None:
        return None if migration == rules.MAIL_TERMS_MIGRATION else await cached(migration)

    monkeypatch.setattr(instances, "fleet_state_cached", unread)
    with pytest.raises(BackendUnavailableError) as refused:
        ops._put(claim, _thread(access=_access(world, A)))
    assert (refused.value.extra["reason"], refused.value.extra["retry_after_s"]) == (
        "fleet_unread",
        mail_access.FLEET_RETRY_S,
    )
    answer = _batch(claim, _thread(document_id="conv-3", access=_access(world, A)))
    assert [(r.status, r.error_code, r.reason) for r in answer.results] == [
        ("failed", BackendUnavailableError.code, "fleet_unread")
    ]
    assert not lane.docs


def test_a_list_past_the_cap_answers_acl_too_large(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    heads: None,
    maps: Any,
    inside: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    _Mail(monkeypatch, HELP)
    _open(world)
    claim = _reported(world, A, B)
    monkeypatch.setattr(settings, "knowledge_source_acl_max_entries", 1)
    assert ops._put(claim, _thread(access=_access(world, A, B))).status == "acl_too_large"


# The put statuses a worker of the release before this gate counts: any other fails its
# turn (`_PUT_COUNTED` and `stored` in its `sync._count_put`).
_OLDER_WORKER_COUNTS = frozenset(
    {
        "stored",
        "unchanged",
        "too_large",
        "over_cap",
        "over_budget",
        "access_missing",
        "mailbox_refused",
    }
)


def test_an_older_workers_thread_past_the_gate_is_written_with_its_list_unchecked(
    world: ops._World,
    lane: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    heads: None,
    maps: Any,
    inside: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn of a worker that does not list `mail_members`, which deploys apart
    from the servers and so may run past the gate, is answered a member status it does not
    know, which fails every turn of the source until the worker is upgraded, or has its
    thread written with another list than the one it sent; and when a turn of a worker
    that lists the word is not held to the member report."""
    src = world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    _Mail(monkeypatch, HELP)
    _open(world)
    # The older worker reports the mailbox's evidence and never its members.
    ops._done(ops._claim().claim, mailbox_evidence=_EVIDENCE)
    world.now += timedelta(days=1)
    claim = ops._claim().claim
    assert mail_access.MEMBERS_TURN_KEY not in world.detail()
    uri = assigned_uri(src.source_id, "conv-1") + mirror_uri_suffix(src.source_id)
    answer = ops._put(claim, _thread(access=_access(world, A, B)))
    assert answer.status == "stored"
    assert access_list.from_json(lane.docs[uri]["access_json"]).emails == (A, B)
    batch = _batch(claim, _thread(document_id="conv-2", access=_access(world, A, B, C)))
    assert _statuses(batch) == ["stored"]
    monkeypatch.setattr(settings, "knowledge_source_acl_max_entries", 1)
    capped = ops._put(claim, _thread(document_id="conv-3", access=_access(world, A, B)))
    batch = _batch(claim, _thread(document_id="conv-4", access=_access(world, A, B)))
    assert (capped.status, _statuses(batch)) == ("access_missing", ["access_missing"])
    assert {answer.status, capped.status, *_statuses(batch)} <= _OLDER_WORKER_COUNTS
    monkeypatch.setattr(settings, "knowledge_source_acl_max_entries", 100)
    # This build's worker lists the word: its turn's threads wait for a member report.
    ops._done(claim)
    world.now += timedelta(days=1)
    claim = ops._claim(**_MEMBERS).claim
    longer = {
        **RECORD,
        "messages": [*RECORD["messages"], _message(3, {"name": "Ana", "email": A}, "Done.")],
    }
    answer = ops._put(claim, _thread(longer, revision="r2", access=_access(world, A, B)))
    assert answer.status == "mailbox_members_unknown"
    assert access_list.from_json(lane.docs[uri]["access_json"]).emails == (A, B)


def test_a_mirrored_mail_sources_claim_records_the_word_for_its_own_turn_alone(
    world: ops._World, mirror: _Mirrors, claims: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the claim's record of `mail_members` names another turn's holder or is
    kept past the source's next claim, whose worker may not list the word."""
    world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    _Mail(monkeypatch, HELP)
    _open(world)
    claim = ops._claim(**_MEMBERS).claim
    detail = world.detail()
    holder = turns._holder(claim)
    assert detail[mail_access.MEMBERS_TURN_KEY] == {"holder": holder}
    assert mail_access.members_declared(detail, holder)
    assert not mail_access.members_declared(detail, turns._holder("w1.1.another"))
    ops._done(claim)
    world.now += timedelta(days=1)
    ops._claim()
    assert mail_access.MEMBERS_TURN_KEY not in world.detail()


def test_a_claim_of_a_source_with_no_mailbox_records_no_member_check(
    world: ops._World, mirror: _Mirrors, claims: Any
) -> None:
    """Fails when a claim that lists `mail_members` writes the sync state of a mirrored
    source that names no mailbox, whose threads no member report holds."""
    world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    _open(world)
    ops._claim(**_MEMBERS)
    assert mail_access.MEMBERS_TURN_KEY not in world.detail()


def _bounded_to_a_week(monkeypatch: pytest.MonkeyPatch, src: Any) -> None:
    """`src`'s card bounds its copies to 7 days."""
    card = (src.namespace, src.name, src.source_id)

    async def read_cards(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        terms = json.dumps({"storage": "bounded", "bounded_days": 7})
        return {card: {"terms_override": terms}} if card in [tuple(k) for k in keys] else {}

    monkeypatch.setattr(catalog_store, "read_cards", read_cards)


def test_a_put_unchanged_past_the_rederive_age_is_written_again(
    world: ops._World,
    lane: ops._Library,
    vectors: Any,
    claims: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a worker-fed copy under terms bounded to 7 days is answered `unchanged`
    once it is past its re-derive age, so the leg would purge a copy the worker still
    sends, when its copy does not name when it was derived, when the copy written anew
    keeps the vectors of the one derived earlier, or when a new revision of the same text
    is derived and embedded again."""
    src = world.assign()
    _bounded_to_a_week(monkeypatch, src)
    uri = assigned_uri(src.source_id, "page-1")
    claim = ops._claim().claim
    assert ops._put(claim).status == "stored"
    metadata = json.loads(lane.docs[uri]["metadata"])
    assert metadata["source_terms"] == rolling.TERMS
    assert metadata["derived_at"] == world.now.replace(microsecond=0).isoformat()
    assert ops._put(claim).status == "unchanged"
    calls = lane.embedder.calls
    world.now += timedelta(minutes=1)
    assert ops._put(claim, ops._upload(revision="r2")).status == "unchanged"
    assert json.loads(lane.docs[uri]["metadata"])["derived_at"] == metadata["derived_at"]
    assert lane.embedder.calls == calls
    ops._done(claim)
    world.now += timedelta(days=6)
    ttl_cache.clear_all()
    claim = ops._claim().claim
    calls = lane.embedder.calls
    assert ops._put(claim).status == "stored"
    assert json.loads(lane.docs[uri]["metadata"])["derived_at"] > metadata["derived_at"]
    # Every window was embedded again, though the live chunks hold its vector.
    assert lane.embedder.calls == calls + 1


def test_a_batch_entry_past_the_rederive_age_is_embedded_again(
    world: ops._World,
    lane: ops._Library,
    vectors: Any,
    claims: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a put_batch entry of a worker-fed source under terms bounded to 7 days
    is answered `unchanged` past its re-derive age, is written anew with the vectors of
    the copy derived earlier, or when an entry whose text is unchanged, beside one whose
    text changed, is derived and embedded again: the batch would pay an embedding for
    every copy its worker sends again."""
    src = world.assign()
    _bounded_to_a_week(monkeypatch, src)
    uri = assigned_uri(src.source_id, "page-1")
    claim = ops._claim().claim
    assert _statuses(_batch(claim, _entry("page-1"))) == ["stored"]
    derived = json.loads(lane.docs[uri]["metadata"])["derived_at"]
    assert _statuses(_batch(claim, _entry("page-1"))) == ["unchanged"]
    world.now += timedelta(minutes=1)
    calls = lane.embedder.calls
    # A new revision of the same text keeps the copy's derivation and its vectors.
    assert _statuses(_batch(claim, _entry("page-1", revision="r2"))) == ["stored"]
    assert json.loads(lane.docs[uri]["metadata"])["derived_at"] == derived
    assert lane.embedder.calls == calls
    # Beside a new text, which alone is derived at the write and embedded.
    embedded: list[str] = []
    embed_many = lane.embedder.embed_many

    async def counted(texts: list[str]) -> list[list[float]]:
        embedded.extend(texts)
        return await embed_many(texts)

    monkeypatch.setattr(lane.embedder, "embed_many", counted)
    sent = _batch(claim, _entry("page-1", revision="r3"), _entry("page-2", "# Two\n\nNew."))
    assert _statuses(sent) == ["stored", "stored"]
    assert json.loads(lane.docs[uri]["metadata"])["derived_at"] == derived
    other = json.loads(lane.docs[assigned_uri(src.source_id, "page-2")]["metadata"])
    assert other["derived_at"] > derived
    assert embedded and all("page-1" not in text for text in embedded)
    ops._done(claim)
    world.now += timedelta(days=6)
    ttl_cache.clear_all()
    claim = ops._claim().claim
    calls = lane.embedder.calls
    assert _statuses(_batch(claim, _entry("page-1"))) == ["stored"]
    assert json.loads(lane.docs[uri]["metadata"])["derived_at"] > derived
    assert lane.embedder.calls == calls + 1


# ---- a mailbox upload's copy, on the server ----


def test_a_mailbox_upload_stores_a_copy_with_the_mailboxs_list_and_names_its_uploader(
    world: ops._World,
    library: ops._Library,
    mirror: _Mirrors,
    claims: Any,
    heads: None,
    maps: Any,
    inside: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace admin's upload for a mailbox, written by the source's own
    write path under its turn lease, is not stored in the source's mirror as its copy, under
    the sync worker's actor and class `imported`, with the list the mailbox's newest thread
    carries, its subject as its title and the metadata that marks it uploaded and places it
    in its thread; when no audit row names the admin who uploaded it; when the sync state
    does not name the mailbox with what the copy's list holds; or when the worker's `stored`
    lists it, which would report it absent."""
    src = world.assign(access=MIRRORED_ACCESS, permission_lag_bound_s=7200)
    _Mail(monkeypatch, HELP)
    _open(world)
    claim = _reported(world, A, B)
    assert ops._put(claim, _thread(access=_access(world, A, B))).status == "stored"
    worker_uri = assigned_uri(src.source_id, "conv-1") + mirror_uri_suffix(src.source_id)
    worker_row = library.docs[worker_uri]
    report = {
        "address": HELP,
        "members_sha256": mail_access.members_sha256((A, B)),
        "members_n": 2,
        "complete": True,
    }
    ops._done(claim, mailbox_evidence=_EVIDENCE, mailbox_members=[report])
    world.leases.clear()  # the upkeep the last commit defers gives the turn's lease up

    class _Lease:
        def __init__(self, name: str) -> None:
            self.name = name

        @contextlib.asynccontextmanager
        async def renewed(self) -> AsyncIterator[None]:
            try:
                yield
            finally:
                await world.release_turn(self.name, world.leases[self.name][0])

    async def take(name: str, *, ttl_s: float, holder: str, **_: Any) -> _Lease | None:
        held = await world.turn_holder(name)
        if held is not None and not held.stale:
            return None
        world.leases[name] = (holder, world.now, ttl_s)
        return _Lease(name)

    async def mailbox_access(org: str, home: str, source_id: str, mailbox: str) -> str:
        """The newest thread of the mailbox the source holds: the one its worker sent."""
        assert (home, source_id, mailbox) == (worker_row["namespace"], src.source_id, HELP)
        return str(worker_row["access_json"])

    monkeypatch.setattr(leases, "take", take)
    monkeypatch.setattr(source_store, "get_source", world.get_source)
    monkeypatch.setattr(source_store, "mailbox_access", mailbox_access)
    data = (
        f"From: Ana Ruiz <{A}>\nTo: {HELP}\nDate: Mon, 2 Feb 2026 10:00:00 +0000\n"
        "Subject: Invoice\nMessage-ID: <u1@example.com>\nContent-Type: text/plain\n\n"
        "Where is my invoice?\n"
    ).encode()
    source_uri = "mail/help-2026.mbox"
    mail = {"mailbox": HELP, "mail_source": src.name, "source_id": src.source_id}
    job = {
        "org": ops.ORG,
        "namespace": ops.HOME,
        "ingestion_id": "job-1",
        "source_uri": source_uri,
        "filename": "thread.eml",
        "content_type": "message/rfc822",
        "sha256": hashlib.sha256(data).hexdigest(),
        "tags": ["mail"],
        "options": json.dumps({"format": "mail", "mail": mail}),
        "actor": "user:wes",
    }

    async def not_cancelled() -> bool:
        return False

    counts = asyncio.run(mail_ingest.run_mail_job(job, data, not_cancelled))
    assert (counts.kept, counts.refused) == (1, [])
    (thread,) = mail_rules.threads_of([parse_eml(data)], window_days=30)
    document_id = mail_rules.mailbox_document_id(source_uri, thread.key)
    uri = assigned_uri(src.source_id, document_id) + mirror_uri_suffix(src.source_id)
    row = library.docs[uri]
    assert (row["namespace"], row["actor"], row["source_class"]) == (
        worker_row["namespace"],
        SYNC_WORKER_ACTOR,
        "imported",
    )
    assert row["title"] == "Invoice" and "Where is my invoice?" in row["content"]
    assert access_list.from_json(row["access_json"]) == access_list.from_json(
        worker_row["access_json"]
    )
    assert "mail" in row["tags"] and row["superseded_at"] is None
    metadata = json.loads(row["metadata"])
    assert {k: metadata.get(k) for k in _UPLOADED_KEYS} == {
        MAIL_UPLOAD_KEY: sha256_text(HELP),
        "source_document_id": document_id,
        "source_revision": job["sha256"],
        "source_item_type": "email_thread",
        "ingested_format": "email_thread",
        "mailbox": HELP,
        "thread_key": f"c:{document_id}",  # its conversation, as a source names it
        "part": 0,
        "parts": 1,
    }
    assert [t.speaker for t in maps[uri].turns] == ["Ana Ruiz"]
    (uploaded,) = [a for a in library.audits if a["actor"] == "user:wes"]
    assert (uploaded["event_type"], uploaded["namespace"]) == ("knowledge.ingest", row["namespace"])
    assert uploaded["subject"] == {
        "source_id": src.source_id,
        "address_sha256": removal_audit.address_sha256(uri),
        "mailbox_sha256": sha256_text(HELP),
        "ingestion_id": "job-1",
    }
    listed = access_list.from_json(worker_row["access_json"])
    assert world.detail()[mail_rules.UPLOADED_MAILBOXES_KEY] == {
        HELP: {"members": report["members_sha256"], "checked_at": listed.checked_at}
    }
    assert world.leases == {}
    # The worker's listing at its next turn holds its own thread alone.
    world.now += timedelta(days=1)
    claim = ops._claim(**_MEMBERS).claim
    assert [i.document_id for i in ops._stored(claim).items] == ["conv-1"]


# The metadata keys the copy of an uploaded thread is compared by.
_UPLOADED_KEYS = (
    MAIL_UPLOAD_KEY,
    "source_document_id",
    "source_revision",
    "source_item_type",
    "ingested_format",
    "mailbox",
    "thread_key",
    "part",
    "parts",
)
