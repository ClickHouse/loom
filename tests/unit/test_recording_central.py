"""A recording source among the central sources: the kind proves each copy's list for a
participants audience on its recorded meetings, and its card shows that word proven while
a namespace audience keeps the mode it had; its audience is the one choice of who reads its
copies, which a sent `access` only echoes and an update never changes; the proof's check
refuses a participants audience a release does not prove; one meeting store account is one
tenant, which a second registration is warned of; and no recording source waits for an
acknowledgement. The meeting store, the registry and the fleet are fakes."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from server.auth import authz
from server.clients import recording
from server.core.errors import BadConfigError
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import (
    collection_wide_ack,
    conformance,
    mirrors,
    source_covering,
    source_probes,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import exposure, modes, recording_scope
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds import recording as recording_kind
from server.knowledge.domain.native_proof import NATIVE_PROVEN, native_digest
from server.knowledge.domain.source_contract import NATIVE_WORDS, DataSet
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as source_store
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import arg_check
from tests.integration import native_conformance
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import scoped as scoped  # the fixture

WORKER = Path(__file__).resolve().parents[2] / "source_worker"
MIRROR = "acl-0123456789abcdef01234567"
MEETING = "85746065432"
# Two apps of one store account, and an app of another account.
CREDENTIAL = json.dumps({"account_id": "acct-1", "client_id": "app-1", "client_secret": "s-1"})
OTHER_APP = json.dumps({"account_id": "acct-1", "client_id": "app-2", "client_secret": "s-2"})
OTHER_ACCOUNT = json.dumps({"account_id": "acct-2", "client_id": "app-1", "client_secret": "s-1"})
IDS = {"provider": "zoom", "ids": [MEETING]}
PARTICIPANTS = IDS | {"audience": "participants"}
USERS = {"provider": "zoom", "scope": "users", "users": ["ada@example.com"], "backfill_days": 30}
# The tenant lookup the registry fixture leaves out: a recording source's needs no store.
TENANT_ID = source_covering.tenant_id


@pytest.fixture
def meeting_store(fake: _Store, scoped: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> _Store:
    """Sign-in and mirrored sources on, the namespace's mirror, and a meeting store whose
    credential reads each meeting's participants; `fake.probes` logs each request."""
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)

    async def _mirror(org: str, namespace: str, **_: Any) -> str:
        return MIRROR

    async def _probe(kind: str, config: dict[str, Any], credential: str, **_: Any) -> Any:
        fake.probes.append((kind, config, credential))
        return source_probes.Probe(documents=2, participants="available")

    monkeypatch.setattr(mirrors, "ensure_mirror", _mirror)
    monkeypatch.setattr(source_probes, "probe", _probe)
    return fake


def _add_calls(config: dict[str, Any], **kw: Any) -> Any:
    return _add(name="calls", kind="recording", config=config, credential=CREDENTIAL, **kw)


def _refusal(call: Any) -> dict[str, Any]:
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(call)
    return refused.value.to_detail()


def _source(config: dict[str, Any], **kw: Any) -> KnowledgeSource:
    access = domain.MIRRORED_ACCESS if config.get("audience") == "participants" else "namespace"
    fields = {"namespace": NS, "name": "calls", "source_id": "s-calls", "access": access} | kw
    return KnowledgeSource(org=ORG, kind="recording", config=config, **fields)


# ---- the proof ----------------------------------------------------------------------------


async def _qualified(monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[str, str]]:
    """The harness's verdict on the recorded meetings, by word claimed."""
    monkeypatch.syspath_prepend(str(WORKER))
    from loom_source_worker.conformance.harness import qualify

    fixtures = native_conformance.FIXTURES / "recording"
    subject = native_conformance.recording_subject(fixtures, monkeypatch)
    deadline = asyncio.get_running_loop().time() + 60
    result = await qualify(
        subject, stage="offline", deadline=deadline, now=lambda: datetime.now(UTC)
    )
    claimed = (r for r in result.results if r.outcome != "not_claimed")
    return {r.word: (r.outcome, r.reason) for r in claimed}


async def test_the_harness_proves_each_meeting_s_list_over_the_recorded_meetings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a meeting's copy is not read by its host, its participants with an email,
    a mixed-case email lower-cased, and the source's groups, or when a meeting whose
    participants the store does not report names more than its host and the groups."""
    assert await _qualified(monkeypatch) == {"document_permissions": ("proven", "")}
    assert NATIVE_PROVEN["recording"] == frozenset({"document_permissions"})


def _dropping_the_second_attendee(found: Any) -> Any:
    return dataclasses.replace(
        found, emails=tuple(e for e in found.emails if e != "ada@example.test")
    )


def _naming_the_attendee_without_an_email(found: Any, people: Any) -> Any:
    unnamed = tuple(p.name.lower() for p in people if not p.email)
    return dataclasses.replace(found, emails=(*found.emails, *unnamed))


@pytest.mark.parametrize("wrong", ["drops", "adds"])
async def test_a_list_that_drops_an_attendee_or_names_one_without_an_email_fails(
    monkeypatch: pytest.MonkeyPatch, wrong: str
) -> None:
    """Fails when the proof passes a turn whose list leaves out a participant with an email,
    or names a participant the store gave no email for."""
    access = recording_kind.access

    def changed(host: str, people: Any, rs: Any, at: datetime, *, known: bool) -> Any:
        found = access(host, people, rs, at, known=known)
        if found is None:
            return None
        if wrong == "drops":
            return _dropping_the_second_attendee(found)
        return _naming_the_attendee_without_an_email(found, people)

    monkeypatch.setattr(recording_kind, "access", changed)
    assert await _qualified(monkeypatch) == {"document_permissions": ("failed", "grant_mismatch")}


# ---- the card -----------------------------------------------------------------------------


def test_a_participants_audience_card_shows_the_word_proven_by_the_release() -> None:
    caps, report = conformance.qualified(_source(PARTICIPANTS), {})
    state = caps.words["document_permissions"]
    assert (state.declared, state.proven, state.reason) == (True, True, "")
    assert report is None and caps.spec_digest == native_digest("recording")
    # No other word is declared, so the card shows no word CI does not prove.
    assert {w for w, s in caps.words.items() if s.declared} == {"document_permissions"}


@pytest.mark.parametrize("team_namespace", [False, True])
def test_a_namespace_audience_keeps_the_mode_it_had(
    monkeypatch: pytest.MonkeyPatch, team_namespace: bool
) -> None:
    """Fails when declaring the word for a participants audience lifts or lowers the
    ceiling a namespace audience's copies read at."""
    src = _source(IDS)

    def ceiling(words: frozenset[str]) -> tuple[modes.Rung, frozenset[str]]:
        caps, _ = conformance.qualified(src, {})
        data_set = DataSet("documents", words)
        kw: dict[str, Any] = {"team_namespace": team_namespace, "access": src.access}
        return modes.capability_ceiling(caps, data_set, **kw), modes.provable(caps, data_set, **kw)

    now = ceiling(NATIVE_WORDS["recording"])
    # The release before: the kind declared and proved no word.
    monkeypatch.setattr(conformance, "NATIVE_WORDS", MappingProxyType({"recording": frozenset()}))
    monkeypatch.setattr(conformance, "NATIVE_PROVEN", MappingProxyType({}))
    assert ceiling(frozenset()) == now


# ---- one choice of who reads --------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "access"),
    [
        (IDS, "mirrored"),
        (IDS, "observed"),
        (PARTICIPANTS, "namespace"),
        (PARTICIPANTS, "observed"),
    ],
    ids=[
        "namespace-mirrored",
        "namespace-observed",
        "participants-namespace",
        "participants-observed",
    ],
)
def test_an_access_other_than_the_audience_s_is_refused_before_the_store_is_asked(
    meeting_store: _Store, config: dict[str, Any], access: str
) -> None:
    for dry_run in (True, False):
        detail = _refusal(
            app.handle_knowledge_source_add(_add_calls(config, access=access, dry_run=dry_run))
        )
        assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "access_audience_mismatch")
        assert "config.audience" in detail["message"]
        assert "send no access or the matching one" in detail["message"]
    assert meeting_store.probes == [] and (ORG, NS, "calls") not in meeting_store.rows


@pytest.mark.parametrize(
    ("config", "access"),
    [(PARTICIPANTS, "mirrored"), (PARTICIPANTS, None), (IDS, "namespace"), (IDS, None)],
    ids=["participants-mirrored", "participants-unsent", "namespace-namespace", "namespace-unsent"],
)
def test_the_audience_s_own_access_or_none_is_stored_as_the_audience_reads(
    meeting_store: _Store, config: dict[str, Any], access: str | None
) -> None:
    dry = asyncio.run(
        app.handle_knowledge_source_add(_add_calls(config, access=access, dry_run=True))
    )
    # The audience is the pick, so the check offers no other.
    assert dry.paths is None and dry.ack_hash in (None, "")
    asyncio.run(app.handle_knowledge_source_add(_add_calls(config, access=access)))
    src = meeting_store.rows[(ORG, NS, "calls")]
    attendees = config.get("audience") == "participants"
    assert src.access == (domain.MIRRORED_ACCESS if attendees else domain.NAMESPACE_ACCESS)
    assert domain.recording_mirrored(src) is attendees


# ---- no path change -----------------------------------------------------------------------


def test_an_update_of_the_audience_is_refused_with_the_way_to_change_it(
    meeting_store: _Store,
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add_calls(IDS)))
    before = meeting_store.rows[(ORG, NS, "calls")]
    sent = KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="calls", config=PARTICIPANTS)
    detail = _refusal(app.handle_knowledge_source_update(sent))
    assert (detail["reason"], detail["message"]) == (
        "audience_change",
        recording_scope.AUDIENCE_CHANGE_TEXT,
    )
    assert "remove the source and add it again" in detail["message"]
    assert "backfill_days" in detail["message"]
    assert "Decisions a person confirmed, pinned or edited" in detail["message"]
    assert meeting_store.rows[(ORG, NS, "calls")] is before


def test_an_update_s_access_is_named_unread_and_changes_nothing(meeting_store: _Store) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add_calls(PARTICIPANTS)))
    before = meeting_store.rows[(ORG, NS, "calls")]
    op = OPERATIONS_BY_NAME["knowledge.source.update"]
    args = {"org": ORG, "namespace": NS, "name": "calls", "recording_links": False}
    block = arg_check.ignored_block(op, args | {"access": "namespace"})
    assert block["ignored_args"] == ["access"] and arg_check.refusal(op, block) is None
    out = asyncio.run(app.handle_knowledge_source_update(op.input_model.model_validate(args)))
    assert out.recording_links is False
    after = meeting_store.rows[(ORG, NS, "calls")]
    assert (after.access, after.config) == (before.access, before.config)
    assert after.access == domain.MIRRORED_ACCESS


# ---- the proof's check --------------------------------------------------------------------


def test_a_release_without_the_proof_refuses_a_participants_audience(
    meeting_store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    unproven = {k: v for k, v in NATIVE_PROVEN.items() if k != "recording"}
    monkeypatch.setattr(domain, "NATIVE_PROVEN", MappingProxyType(unproven))
    assert not domain.mirror_capable("recording")
    detail = _refusal(app.handle_knowledge_source_add(_add_calls(PARTICIPANTS, dry_run=True)))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "capability_missing")
    assert "document_permissions" in detail["message"]
    assert meeting_store.probes == []
    asyncio.run(app.handle_knowledge_source_add(_add_calls(IDS)))
    assert meeting_store.rows[(ORG, NS, "calls")].access == domain.NAMESPACE_ACCESS


# ---- one account, one tenant --------------------------------------------------------------


def test_one_store_account_is_one_tenant_whatever_its_app() -> None:
    one, other_app = recording.tenant_key(CREDENTIAL), recording.tenant_key(OTHER_APP)
    assert one == other_app != recording.tenant_key(OTHER_ACCOUNT)
    assert one != recording.credential_key(CREDENTIAL)
    for secret in ("app-1", "s-1", "acct-1"):
        assert secret not in one
    with pytest.raises(recording.CredentialRefused):
        recording.tenant_key('{"client_id": "app-1"}')
    tenant = asyncio.run(source_covering.tenant_id("recording", CREDENTIAL, {}))
    assert source_covering.key_of("recording", tenant) == f"recording:{one}"


@pytest.mark.parametrize("reads_it", [True, False])
def test_a_second_add_of_one_account_is_warned_of_naming_what_the_caller_reads(
    meeting_store: _Store, monkeypatch: pytest.MonkeyPatch, reads_it: bool
) -> None:
    held = _source(IDS, namespace="sales", name="sales-calls", source_id="s-sales")
    held = dataclasses.replace(held, tenant_key=f"recording:{recording.tenant_key(OTHER_APP)}")

    async def _shared(org: str, kinds: Any, **_: Any) -> list[KnowledgeSource]:
        return [s for s in (held, *meeting_store.rows.values()) if s.kind in kinds]

    async def _readable(org: str, namespaces: list[str], *, unverified: str) -> list[str]:
        return list(namespaces) if reads_it else []

    monkeypatch.setattr(source_covering, "tenant_id", TENANT_ID)
    monkeypatch.setattr(source_store, "shared_sources_of", _shared)
    monkeypatch.setattr(authz, "readable_among", _readable)
    dry = asyncio.run(app.handle_knowledge_source_add(_add_calls(PARTICIPANTS, dry_run=True)))
    [warning] = dry.warnings
    assert warning.code == "already_registered"
    named = [(r.namespace, r.name) for r in warning.registrations]
    assert named == ([("sales", "sales-calls")] if reads_it else [])
    assert ("sales" in warning.message) is reads_it and warning.hidden == (0 if reads_it else 1)
    asyncio.run(
        app.handle_knowledge_source_add(_add_calls(PARTICIPANTS, duplicate_reason="segment"))
    )
    src = meeting_store.rows[(ORG, NS, "calls")]
    assert (src.tenant_key, src.duplicate_reason) == (held.tenant_key, "segment")


# ---- no acknowledgement -------------------------------------------------------------------


@pytest.mark.parametrize("config", [USERS, IDS], ids=["users", "ids"])
def test_no_recording_source_needs_an_acknowledgement(config: dict[str, Any]) -> None:
    src = _source(config)
    assert not exposure.needs_ack(src, exposure.caps_of("recording"))
    assert collection_wide_ack.state(src) is None


def test_a_namespace_audience_add_is_stored_serving_with_no_acknowledgement(
    meeting_store: _Store, scoped: dict[str, Any]
) -> None:
    out = asyncio.run(
        app.handle_knowledge_source_add(_add_calls(USERS | {"participants_notified": True}))
    )
    src = meeting_store.rows[(ORG, NS, "calls")]
    assert src.access == domain.NAMESPACE_ACCESS and domain.served(src)
    assert not src.collection_wide_ack and not src.ack_due_at
    assert collection_wide_ack.state(src) is None
    assert "collection_wide_ack" not in {a.field for a in out.applied or []}
