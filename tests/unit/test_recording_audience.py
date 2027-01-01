"""A recording source whose audience is each meeting's attendees: a mirrored source the
gate governs and the miner leaves alone, its copies in the namespace's mirror at their
address with the source's suffix, each with an access list of its host, its participants
with an email and the source's groups; the controls it refuses with the sentence its
form shows, the deployments and credentials that cannot serve it, and what a namespace's
reader sees of its walk. Its turns: an ids scope listing from its last stamp, a turn an
unread opt-out list blocks and a readable one read once, a covered participant kept on
the list, a document rule set after the add, and a removal that retires its own copies
alone. Its listing row: recorded by a turn a waiting meeting, a failed user listing, the
store's rate limit or the pass bound cut short, and held back by a refusal that stops the
source, a list left unwritten or a publication owed."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import ANY

import pytest

from server.auth.authz import Role
from server.clients import recording
from server.code.app.index.pass_budget import PassBudget
from server.core.ch import sequential_reads_active
from server.core.errors import BadConfigError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceProbe,
    KnowledgeSourceRotateInput,
    KnowledgeSourceSetRetentionInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import (
    mirrors,
    private_sync,
    recording_summaries,
    source_claims,
    source_controls,
    source_probes,
    source_retirements,
    source_sync,
    source_sync_mirror,
    source_sync_recording,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import access_list, mining, recording_scope
from server.knowledge.domain import sources as domain
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.kinds import recording as recording_kind
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.transcripts import OPTED_OUT_LABEL
from server.knowledge.store import documents
from server.knowledge.store import source_retirements as retirement_queue
from server.settings import settings
from tests.fixtures.recording_store import SCOPES, RecordingStore
from tests.unit.principals import acting_as
from tests.unit.source_claims_fake import FakeLeases
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_knowledge_source_recordings import (
    MEETING,
    ZOOM_KEY,
    ZOOM_SCOPES,
    _ago,
    _Stores,
    _zoom_recording,
)
from tests.unit.test_knowledge_source_recordings import _source as _ids_source
from tests.unit.test_knowledge_source_recordings import stores as stores  # the fixture
from tests.unit.test_knowledge_source_sync import _detail, _World, rules_in_force  # noqa: F401
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_sources import (
    NS,
    ORG,
    SECRET,
    _add,
    _auth,
    _Governed,
    _group_audience,
    _Store,
)
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture
from tests.unit.test_knowledge_sources import no_grant_reads as no_grant_reads  # the fixture
from tests.unit.test_knowledge_sources import scoped as scoped  # the fixture
from tests.unit.test_recording_discovery import (
    NAME,
    ORDER,
    SOURCE_ID,
    USERS,
    _cut_after,
    _days_ago,
    _scoped,
)
from tests.unit.test_recording_discovery import store as store  # the fixture
from tests.unit.test_recording_optout import (
    COVERED_EMAIL,
    COVERED_NAME,
    _Lists,
    _meeting_transcript,
)

MIRROR = "acl-0123456789abcdef01234567"
GROUPS = ["team@example.com"]
ATTENDEES = {"audience": "participants", "audience_groups": GROUPS}
PARTICIPANTS_SCOPE = "meeting:read:list_past_participants:admin"
SUMMARY_SCOPES = "meeting:read:summary:admin meeting:read:list_summaries:admin"
# A worker source's switches, which a source the server syncs does not read.
ON = {"team_reads_on": True, "copies_on": True}
FORM = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "knowledgeSources.ts"


def _attendees_source(
    name: str = NAME, source_id: str = SOURCE_ID, **config: Any
) -> KnowledgeSource:
    """A users scope, or with `scope="account"` the whole account, read by each meeting's
    attendees and GROUPS."""
    sent = _scoped(**(ATTENDEES | {"backfill_days": 30} | config)).config
    if sent["scope"] == "account":
        sent = {k: v for k, v in sent.items() if k != "users"}
    return dataclasses.replace(
        _scoped(),
        name=name,
        source_id=source_id,
        config=sent,
        access=domain.MIRRORED_ACCESS,
    )


# ---- what kind of source it is ------------------------------------------------------------


def test_an_attendees_source_is_mirrored_governed_and_never_mined_or_served() -> None:
    src = _attendees_source()
    assert domain.recording_mirrored(src) and domain.mirror_synced(src)
    assert domain.governed(src)
    assert not domain.served(src) and not mining.served_mines(src)
    # An older build reads no scope, so it never writes this source's meetings at all.
    assert domain.id_list_config(src) is None
    plain = _scoped()
    assert not domain.recording_mirrored(plain) and domain.served(plain)


def test_its_access_rule_is_the_copy_s_list_or_unavailable_without_sign_in() -> None:
    src = _attendees_source()
    rule = domain.access_rule(src, auth_on=True, mirrors_on=True, **ON)
    assert (rule.reader_policy, rule.stores_copy) == (domain.POLICY_SOURCE_PERMISSION_CHECKED, True)
    # No group membership is read for the source: a group on a copy's list admits nobody.
    assert rule.limits == (domain.LIMIT_GROUPS_NOT_EXPANDED,)
    alone = domain.access_rule(
        _attendees_source(audience_groups=[]), auth_on=True, mirrors_on=True, **ON
    )
    assert alone.limits == ()  # a source that names no group has no group to admit
    for mirrors_on in (True, False):
        off = domain.access_rule(src, auth_on=False, mirrors_on=mirrors_on, **ON)
        assert (off.reader_policy, off.reason) == (
            domain.POLICY_UNAVAILABLE,
            domain.REASON_AUTH_OFF,
        )
    # Mirrored sources turned off after the add stop no attendee's read: the plan reads a
    # shared mirror's copies through their lists with the switch off, and the rule says so.
    assert domain.access_rule(src, auth_on=True, mirrors_on=False, **ON) == rule


def test_a_copy_s_list_names_its_host_its_participants_with_an_email_and_the_groups() -> None:
    rs = recording_scope.parse(_attendees_source().config)[0]
    people = (
        Participant("Ada North", "ada@example.com", "p-1"),
        Participant("Guest", "", ""),
        Participant("Grace West", "grace@example.com", "p-2"),
    )
    at = datetime(2026, 12, 15, 9, tzinfo=UTC)
    found = recording_kind.access("host@example.com", people, rs, at, known=True)
    assert found is not None
    assert set(found.emails) == {"host@example.com", "ada@example.com", "grace@example.com"}
    assert found.groups == tuple(GROUPS) and found.checked_at == at.isoformat()
    unknown = recording_kind.access("host@example.com", (), rs, at, known=False)
    assert unknown is not None and unknown.emails == ("host@example.com",)
    assert unknown.groups == tuple(GROUPS)
    namespace = recording_scope.parse(_scoped().config)[0]
    assert recording_kind.access("host@example.com", people, namespace, at, known=True) is None


def test_the_form_shows_the_refusal_s_sentence_word_for_word() -> None:
    assert f'"{recording_scope.ATTENDEES_ONLY_TEXT}"' in FORM.read_text()


def test_the_edit_shows_the_audience_change_refusal_s_sentence_word_for_word() -> None:
    """The edit names the audience as Add a source's Who reads control does, the rest of
    the refusal as the wire does."""
    text = recording_scope.AUDIENCE_CHANGE_TEXT
    named = {"config.audience": "Who reads", "the other audience": "the other Who reads choice"}
    for wire, form in named.items():
        assert text.count(wire) == 1, wire
        text = text.replace(wire, form)
    assert f'"{text}"' in FORM.read_text()


def test_a_reader_of_the_namespace_sees_the_walk_s_progress_and_never_its_cursor() -> None:
    src = _attendees_source()
    stored = {
        "status": "ok",
        "last_synced_at": "2026-12-15T09:00:00+00:00",
        "window_phase": "backfill",
        "window_end": "2026-11-15",
        "days_listed": 30,
        "days_total": 90,
        "users_walked": 1,
        "users_total": 3,
        "users_not_found": 0,
        "window_advanced_at": "2026-12-15T09:00:00+00:00",
        "window_cursor": {"phase": "full"},
        "users_gone": ["0123456789abcdef"],
        "documents_seen": 12,
    }
    shown = domain.sync_shown(src, json.dumps(stored))
    assert (shown["days_listed"], shown["window_phase"]) == (30, "backfill")
    assert shown["window_advanced_at"] == "2026-12-15T09:00:00+00:00"
    assert "users_gone" not in shown and "window_cursor" not in shown
    assert "documents_seen" not in shown


# ---- registration -------------------------------------------------------------------------


@pytest.fixture
def mirrored_on(fake: _Store, scoped: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Any:
    """Sign-in on, mirrored sources on, the namespace's mirror, and a probe of a credential
    that reads each meeting's participants."""
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)

    async def _mirror(org: str, namespace: str, **_: Any) -> str:
        return MIRROR

    monkeypatch.setattr(mirrors, "ensure_mirror", _mirror)
    probed = {"participants": "available"}

    async def _probe(kind: str, config: dict[str, Any], credential: str, **_: Any) -> Any:
        return source_probes.Probe(documents=2, users=3, participants=probed["participants"])

    monkeypatch.setattr(source_probes, "probe", _probe)
    return probed


def _add_attendees(**kw: Any) -> Any:
    config = recording_scope.stored(recording_scope.parse(_attendees_source().config)[0]) | {
        "participants_notified": True
    }
    return _add(name="calls", kind="recording", config=config | kw.pop("config", {}), **kw)


def _refusal(call: Any) -> dict[str, Any]:
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(call)
    return refused.value.to_detail()


def test_an_attendees_add_is_kept_in_the_mirror(fake: _Store, mirrored_on: Any) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add_attendees()))
    src = fake.rows[(ORG, NS, "calls")]
    assert src.access == domain.MIRRORED_ACCESS and domain.recording_mirrored(src)
    assert src.config["audience"] == "participants" and src.config["audience_groups"] == GROUPS
    assert "and the members of the groups this source names once Loom holds" in out.notice


def test_only_a_namespace_administrator_is_shown_the_groups(
    fake: _Store, mirrored_on: Any, no_grant_reads: None
) -> None:
    """A group is any email, so a person's address may stand for one: list and inspect
    show the groups as they show the people."""
    asyncio.run(app.handle_knowledge_source_add(_add_attendees()))

    async def answers() -> list[dict[str, Any]]:
        listed = await app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS)
        )
        seen = await app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="calls")
        )
        return [listed.sources[0].config, seen.config]

    with acting_as(_auth(Role.VIEWER)):
        assert all("audience_groups" not in c for c in asyncio.run(answers()))
    with acting_as(_auth(Role.ADMIN)):
        assert all(c["audience_groups"] == GROUPS for c in asyncio.run(answers()))


def test_an_update_narrowed_to_an_audience_answers_an_empty_probe_and_no_people_of_a_source_read_by_its_attendees(
    fake: _Store, mirrored_on: Any, no_grant_reads: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update of a recording source read by its attendees, narrowed to an audience,
    answers an empty probe of the config it changes and that config whole, as the call
    sent it; one that sends no `config` answers the config as a list answers it to that
    audience, without the people and the groups. An update that is not narrowed answers
    what its probe found."""
    asyncio.run(app.handle_knowledge_source_add(_add_attendees()))
    stored = fake.rows[(ORG, NS, "calls")].config

    async def answers(**sent: Any) -> tuple[Any, dict[str, Any]]:
        out = await app.handle_knowledge_source_update(
            KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="calls", **sent)
        )
        listed = await app.handle_knowledge_source_list(
            KnowledgeSourceListInput(org=ORG, namespace=NS)
        )
        return out, listed.sources[0].config

    with acting_as(_auth(Role.ADMIN)):
        shorter = stored | {"backfill_days": 7}
        with _group_audience(monkeypatch):
            out, _ = asyncio.run(answers(config=shorter))
        assert out.probe == KnowledgeSourceProbe()
        assert out.config == shorter == fake.rows[(ORG, NS, "calls")].config
        with _group_audience(monkeypatch):
            out, listed = asyncio.run(answers(recording_links=False))
        assert out.config == listed
        assert not {"users", "audience_groups"} & out.config.keys()
        out, _ = asyncio.run(answers(config=stored | {"backfill_days": 5}))
        assert (out.probe.documents, out.probe.users) == (2, 3)


def test_an_attendees_add_needs_mirrored_sources_and_a_participants_scope(
    fake: _Store, mirrored_on: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    detail = _refusal(app.handle_knowledge_source_add(_add_attendees()))
    assert detail["reason"] == domain.REASON_MIRRORED_SOURCES_OFF
    assert fake.probes == []
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    mirrored_on["participants"] = "unavailable"
    detail = _refusal(app.handle_knowledge_source_add(_add_attendees()))
    assert detail["reason"] == "participants_scope_required"
    assert PARTICIPANTS_SCOPE in detail["message"]
    assert (ORG, NS, "calls") not in fake.rows


@pytest.mark.parametrize(
    "asked",
    [{"recording_links": True}, {"retention": {"retention_days": 30, "retention_scope": None}}],
    ids=["recording-links", "retention"],
)
def test_an_attendees_add_refuses_the_namespace_s_controls_with_the_form_s_sentence(
    fake: _Store, mirrored_on: Any, asked: dict[str, Any]
) -> None:
    detail = _refusal(app.handle_knowledge_source_add(_add_attendees(dry_run=True, **asked)))
    assert detail["reason"] == "not_governable"
    assert detail["message"] == recording_scope.ATTENDEES_ONLY_TEXT
    assert (ORG, NS, "calls") not in fake.rows


def test_an_attendees_add_takes_exclusion_rules(
    fake: _Store, mirrored_on: Any, governed: _Governed
) -> None:
    rules = [
        {"kind": "title_contains", "value": {"text": "Interview"}},
        {"kind": "title_contains", "value": {"text": "Offsite"}},
    ]
    asyncio.run(app.handle_knowledge_source_add(_add_attendees(rules=rules)))
    assert (ORG, NS, "calls") in fake.rows and len(governed.rules) == 2


@pytest.mark.parametrize(
    "asked",
    [{"retention_days": 30, "dry_run": True}, {"start_store_check": True}],
    ids=["retention", "store-check"],
)
def test_retention_and_the_store_check_refuse_with_the_form_s_sentence(
    monkeypatch: pytest.MonkeyPatch, asked: dict[str, Any]
) -> None:
    src = _attendees_source()

    async def _found(org: str, namespace: str, name: str) -> KnowledgeSource:
        return src

    monkeypatch.setattr(app, "_source_or_404", _found)
    sent = KnowledgeSourceSetRetentionInput(org=ORG, namespace=NS, name=NAME, **asked)
    detail = _refusal(source_controls.handle_knowledge_source_set_retention(sent))
    assert detail["reason"] == "not_governable"
    assert detail["message"] == recording_scope.ATTENDEES_ONLY_TEXT


def test_an_attendees_update_needs_mirrored_sources(
    fake: _Store, mirrored_on: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add_attendees()))
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    stored = fake.rows[(ORG, NS, "calls")].config
    sent = KnowledgeSourceUpdateInput(
        org=ORG, namespace=NS, name="calls", config=stored | {"backfill_days": 60}
    )
    detail = _refusal(app.handle_knowledge_source_update(sent))
    assert detail["reason"] == domain.REASON_MIRRORED_SOURCES_OFF
    assert fake.rows[(ORG, NS, "calls")].config == stored


def test_an_attendees_source_refuses_recording_links_on_and_takes_them_off(
    fake: _Store, mirrored_on: Any
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add_attendees()))
    on = KnowledgeSourceUpdateInput(
        org=ORG, namespace=NS, name="calls", recording_links=True, confirm="calls"
    )
    detail = _refusal(app.handle_knowledge_source_update(on))
    assert detail["reason"] == "not_governable"
    assert detail["message"] == recording_scope.ATTENDEES_ONLY_TEXT
    off = KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="calls", recording_links=False)
    assert asyncio.run(app.handle_knowledge_source_update(off)).recording_links is False


def test_an_attendees_source_s_new_credential_must_read_participants(
    fake: _Store, mirrored_on: Any
) -> None:
    """Fails when a rotation takes a credential that reads no participants: every later
    copy would list its host and groups alone."""
    asyncio.run(app.handle_knowledge_source_add(_add_attendees()))
    before = fake.rows[(ORG, NS, "calls")]
    new = SECRET.replace("a@b", "c@d")
    rotated = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="calls", credential=new)
    mirrored_on["participants"] = "unavailable"
    detail = _refusal(app.handle_knowledge_source_rotate(rotated))
    assert detail["reason"] == "participants_scope_required"
    assert fake.rows[(ORG, NS, "calls")] == before
    mirrored_on["participants"] = "available"
    asyncio.run(app.handle_knowledge_source_rotate(rotated))
    assert app.credential_of(fake.rows[(ORG, NS, "calls")]) == new


# ---- the turn -----------------------------------------------------------------------------


class _Listings:
    """The listing rows the turns record, and each start they carry."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, str, datetime]] = []


@pytest.fixture
def mirrored(
    world: _World,
    store: RecordingStore,
    monkeypatch: pytest.MonkeyPatch,
) -> _Listings:
    """`_in_mirror`, the participants scope granted, and a meeting store whose every
    meeting was attended by two people with an email and one without."""
    store.scopes = f"{SCOPES} {PARTICIPANTS_SCOPE}"
    store.participants = [
        {"id": "p-1", "name": "Ada North", "user_email": USERS[0]},
        {"id": "p-2", "name": "Linus Park", "user_email": "linus@example.com"},
        {"id": "", "name": "Dial-in guest", "user_email": ""},
    ]
    return _in_mirror(monkeypatch)


def _in_mirror(monkeypatch: pytest.MonkeyPatch) -> _Listings:
    """Sign-in on, mirrored sources on and the namespace's mirror, every turn's costs and
    owed publications read there; answers the listing rows the turns record."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    listings = _Listings()

    async def _mirror(org: str, namespace: str, **_: Any) -> str:
        return MIRROR

    @contextlib.asynccontextmanager
    async def _costs(
        org: str, namespace: str, worker: str, *, source_id: str
    ) -> AsyncIterator[None]:
        assert namespace == MIRROR
        yield

    async def _owed(org: str, namespace: str, suffix: str) -> str:
        assert namespace == MIRROR and suffix.startswith("#")
        return ""

    async def _record(org: str, namespace: str, source_id: str, name: str, started: Any) -> None:
        listings.rows.append((namespace, source_id, started))

    monkeypatch.setattr(mirrors, "ensure_mirror", _mirror)
    monkeypatch.setattr(mirrors, "live_mirror", _mirror)
    monkeypatch.setattr(private_sync, "mirror_costs", _costs)
    monkeypatch.setattr(source_sync_recording.documents, "publications_owed", _owed)
    monkeypatch.setattr(source_sync_mirror.documents, "publications_owed", _owed)
    monkeypatch.setattr(source_sync_mirror.mirror_store, "record_listing", _record)
    return listings


def _copies(world: _World) -> dict[str, dict[str, Any]]:
    return {uri: d for uri, d in world.docs.items() if "#" in uri}


def test_a_meeting_s_copy_is_written_in_the_mirror_for_its_attendees_alone(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
) -> None:
    world.sources = [_attendees_source()]
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(2)))
    before = datetime.now(UTC)
    asyncio.run(source_sync.run_sync())
    ((uri, copy),) = _copies(world).items()
    assert uri.endswith(domain.mirror_uri_suffix(SOURCE_ID))
    assert copy["namespace"] == MIRROR
    assert domain.source_id_tag(SOURCE_ID) in copy["tags"]
    found = access_list.from_json(copy["access_json"])
    assert set(found.emails) == {USERS[0], "linus@example.com"}
    assert found.groups == tuple(GROUPS)
    checked = datetime.fromisoformat(found.checked_at)
    assert before <= checked <= datetime.now(UTC)
    # The listing vouches for the turn's start, under the mirror.
    assert [(ns, sid) for ns, sid, _ in mirrored.rows] == [(MIRROR, SOURCE_ID)]
    assert mirrored.rows[0][2] <= checked
    # The walk's position is the mirror's; the namespace row shows its progress alone.
    own = json.loads(world.states[SOURCE_ID]["detail"])
    assert "window_cursor" in own
    shown = json.loads(world.states[NAME]["detail"])
    assert "window_cursor" not in shown and shown["window_phase"] == "incremental"
    assert shown["users_total"] == 3
    assert own["participants_unknown"] == 0


# Fails when a copy whose participants the store did not answer is counted nowhere, or its
# count reaches the namespace row, where a reader may not read the copies.
def test_a_meeting_whose_attendees_are_unknown_is_read_by_its_host_and_the_groups(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
) -> None:
    store.scopes = SCOPES  # no participant is read
    world.sources = [_attendees_source(scope="users", users=USERS)]
    store.add_meeting(USERS[1], store.meeting("m-1", _days_ago(2)))
    asyncio.run(source_sync.run_sync())
    (copy,) = _copies(world).values()
    found = access_list.from_json(copy["access_json"])
    assert found.emails == (USERS[1],) and found.groups == tuple(GROUPS)
    own = json.loads(world.states[SOURCE_ID]["detail"])
    assert own["participants_unknown"] == 1 and own["changed"] == 1 and own["unconverted"] == 0
    assert "participants_unknown" not in json.loads(world.states[NAME]["detail"])


def test_a_meeting_s_summary_takes_its_transcript_s_list_beside_it_in_the_mirror(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store.scopes += f" {SUMMARY_SCOPES}"
    world.sources = [_attendees_source(summaries=True)]
    started = _days_ago(1)  # inside the settle window an incremental listing reads again
    store.add_meeting(USERS[0], store.meeting("m-1", started))
    store.add_summary(USERS[0], "m-1", started, "## Decisions\n\nShip it.")
    asyncio.run(source_sync.run_sync())
    copies = _copies(world)
    (transcript,) = [u for u in copies if recording_summaries.summary_address(u)]
    summary = recording_summaries.summary_address(transcript)
    assert summary is not None and summary.endswith(domain.mirror_uri_suffix(SOURCE_ID))
    assert set(copies) == {transcript, summary}
    assert copies[summary]["namespace"] == MIRROR
    assert copies[summary]["access_json"] == copies[transcript]["access_json"]

    # A summary changed later, its transcript kept, takes the stored transcript's list
    # from the read that found the transcript, with no read of its own.
    async def _document_at(org: str, namespace: str, uri: str) -> dict[str, Any] | None:
        raise AssertionError(f"{uri} read again")

    monkeypatch.setattr(recording_summaries.store, "document_at", _document_at)
    edited = _days_ago(0.5)
    store.summaries["m-1"] |= {
        "summary_content": "## Decisions\n\nShip it on Monday.",
        "summary_last_modified_time": edited,
    }
    store.summary_rows[USERS[0]][0]["summary_last_modified_time"] = edited
    world.upserts.clear()
    asyncio.run(source_sync.run_sync())
    assert [i.source_uri for i, _ in world.upserts] == [summary]
    assert world.docs[summary]["access_json"] == world.docs[transcript]["access_json"]


def test_two_attendees_sources_keep_their_own_copy_of_one_meeting(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
) -> None:
    leads = ["leads@example.com"]
    world.sources = [
        _attendees_source(),
        _attendees_source(name="leads-calls", source_id="id-leads-calls", audience_groups=leads),
    ]
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(2)))
    asyncio.run(source_sync.run_sync())
    copies = _copies(world)
    assert len(copies) == 2
    groups = {
        uri.rsplit("#", 1)[1]: access_list.from_json(d["access_json"]).groups
        for uri, d in copies.items()
    }
    assert groups == {SOURCE_ID: tuple(GROUPS), "id-leads-calls": tuple(leads)}


def test_a_namespace_audience_keeps_the_plain_address(
    world: _World,
    store: RecordingStore,
) -> None:
    world.sources = [_scoped(backfill_days=30)]
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(2)))
    asyncio.run(source_sync.run_sync())
    (uri,) = world.docs
    assert "#" not in uri and world.docs[uri]["namespace"] == NS
    assert world.docs[uri]["access_json"] == access_list.to_json(access_list.UNREAD)


def test_an_attendees_source_moved_to_meeting_ids_shows_no_walk_once_its_turn_ends(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
) -> None:
    """Fails when the namespace row of an attendees source moved to meeting ids keeps
    showing the phase and window of its walk by scope, as an update or a turn writes it,
    or its mirror row keeps the walk."""
    world.sources = [_attendees_source()]
    asyncio.run(source_sync.run_sync())
    assert set(recording_scope.SHOWN_KEYS) <= set(json.loads(world.states[NAME]["detail"]))
    ids = {"provider": "zoom", "ids": ["84512345678"], **ATTENDEES}
    world.sources = [dataclasses.replace(world.sources[0], config=ids)]
    assert set(recording_scope.SHOWN_KEYS) <= set(domain.stale_walk_keys(world.sources[0]))
    asyncio.run(source_sync.run_sync())
    assert not set(recording_scope.SHOWN_KEYS) & set(json.loads(world.states[NAME]["detail"]))
    assert not set(recording_scope.WALK_KEYS) & set(json.loads(world.states[SOURCE_ID]["detail"]))


@pytest.mark.parametrize("where", ["token", "users", "bound"])
def test_a_turn_that_stops_the_source_records_no_listing(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    """A credential refused at the token exchange, or once the store was open on the
    account's users, and an account over the user bound each stop the source until an
    admin acts: the copies lapse with it."""

    async def _refused(*_: Any, **__: Any) -> Any:
        raise recording.CredentialRefused("http_401", status=401)

    if where == "token":
        monkeypatch.setattr(source_sync_recording, "open_session", _refused)
    elif where == "users":
        monkeypatch.setattr(recording, "list_users", _refused)
    else:
        monkeypatch.setattr(settings, "knowledge_recording_account_max_users", 2)
    world.sources = [_attendees_source(scope="account")]
    asyncio.run(source_sync.run_sync())
    assert mirrored.rows == [] and _copies(world) == {}
    status = "too_many_users" if where == "bound" else "credential_invalid"
    assert json.loads(world.states[NAME]["detail"])["status"] == status


@pytest.fixture
def rewrites(world: _World, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The list-only rewrites the turns write, each stored over its copy."""
    rows: list[dict[str, Any]] = []

    async def _get_many(org: str, namespace: str, uris: list[str], **kw: Any) -> list[Any]:
        found = [await documents.get_one(org, namespace, uri) for uri in uris]
        return [d for d in found if d is not None]

    async def _insert_many(written: list[Any], *, over: Any, **kw: Any) -> int:
        for row in written:
            rows.append(row)
            world.docs[row["source_uri"]]["access_json"] = row["access_json"]
        return len(written)

    monkeypatch.setattr(documents, "get_many_by_uris", _get_many)
    monkeypatch.setattr(documents, "insert_many", _insert_many)
    return rows


def _lists(world: _World) -> dict[str, access_list.AccessList]:
    return {uri: access_list.from_json(d["access_json"]) for uri, d in _copies(world).items()}


def test_a_turn_brings_every_stored_copy_s_groups_to_the_source_s_before_it_vouches(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    rewrites: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a listing vouches for a copy whose list names a group the source no
    longer names, when a list whose groups are current is written again, or when an unread
    list is given anyone."""
    world.sources = [_attendees_source()]
    for n in range(3):
        store.add_meeting(USERS[0], store.meeting(f"m-{n}", _days_ago(2 + n)))
    asyncio.run(source_sync.run_sync())
    asyncio.run(source_sync.run_sync())
    assert len(_copies(world)) == 3 and rewrites == [] and len(mirrored.rows) == 2
    unread, *read = sorted(_copies(world))
    world.docs[unread]["access_json"] = ""
    emails = {uri: found.emails for uri, found in _lists(world).items()}
    at_listing: list[dict[str, tuple[str, ...]]] = []
    recorded = source_sync_mirror.mirror_store.record_listing

    async def _record(*args: Any) -> None:
        at_listing.append({uri: found.groups for uri, found in _lists(world).items()})
        await recorded(*args)

    monkeypatch.setattr(source_sync_mirror.mirror_store, "record_listing", _record)
    for groups in (["leads@example.com"], []):
        world.sources = [_attendees_source(audience_groups=groups)]
        rewrites.clear()
        asyncio.run(source_sync.run_sync())
        assert sorted(r["source_uri"] for r in rewrites) == read
        assert at_listing.pop() == {unread: (), **dict.fromkeys(read, tuple(groups))}
        assert {uri: found.emails for uri, found in _lists(world).items()} == emails
        assert _lists(world)[unread] == access_list.UNREAD


def test_a_turn_reads_the_stored_lists_only_until_one_rewrite_brought_them_to_the_groups(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    rewrites: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn reads every stored copy's list again while the groups the last
    rewrite of every list left are still the source's, or when it skips the lists after
    the groups changed, a turn that changed them and stopped short of its rewrite
    included."""
    reads: list[list[str]] = []

    async def _committed(org: str, namespace: str, uris: list[str]) -> dict[str, str]:
        reads.append(uris)
        return {}

    monkeypatch.setattr(documents, "committed_lists", _committed)
    world.sources = [_attendees_source()]
    store.add_meeting(USERS[0], store.meeting("m-0", _days_ago(2)))
    asyncio.run(source_sync.run_sync())
    assert len(reads) == 1
    for _ in range(2):  # the groups every list names: the listing alone
        asyncio.run(source_sync.run_sync())
    assert len(reads) == 1 and len(mirrored.rows) == 3
    leads = ["leads@example.com"]
    # A turn of the new groups that ends before its rewrite forgets the old ones first.
    monkeypatch.setattr(settings, "knowledge_recording_account_max_users", 1)
    world.sources = [_attendees_source(scope="account", audience_groups=leads)]
    asyncio.run(source_sync.run_sync())
    assert len(reads) == 1 and len(mirrored.rows) == 3
    own = json.loads(world.states[SOURCE_ID]["detail"])
    assert own[source_sync_recording.GROUPS_VOUCHED] == ""
    monkeypatch.setattr(settings, "knowledge_recording_account_max_users", 10)
    world.sources = [_attendees_source()]  # back to the groups the lists were last given
    asyncio.run(source_sync.run_sync())
    assert len(reads) == 2 and len(mirrored.rows) == 4
    world.sources = [_attendees_source(audience_groups=leads)]
    asyncio.run(source_sync.run_sync())
    assert len(reads) == 3 and [r["source_uri"] for r in rewrites] == list(_copies(world))
    assert {found.groups for found in _lists(world).values()} == {tuple(leads)}
    asyncio.run(source_sync.run_sync())
    assert len(reads) == 3 and len(mirrored.rows) == 6


def test_a_list_left_unwritten_holds_the_listing_back(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    rewrites: list[dict[str, Any]],
    claims: FakeLeases,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn records the listing while another write held one batch of the
    copies whose groups changed, or stops at that batch."""
    world.sources = [_attendees_source()]
    for n in range(3):
        store.add_meeting(USERS[0], store.meeting(f"m-{n}", _days_ago(2 + n)))
    asyncio.run(source_sync.run_sync())
    mirrored.rows.clear()
    first, *_, last = sorted(_copies(world))
    monkeypatch.setattr(source_sync_mirror, "REWRITE_BATCH", 2)
    claims.busy = {source_claims.claim_name(ORG, MIRROR, first)}
    world.sources = [_attendees_source(audience_groups=["leads@example.com"])]
    asyncio.run(source_sync.run_sync())
    assert [r["source_uri"] for r in rewrites] == [last] and mirrored.rows == []
    own = json.loads(world.states[SOURCE_ID]["detail"])
    assert "another write held a stored copy" in own["error"]


def test_an_ids_scope_lists_from_its_last_complete_listing(
    world: _World,
    stores: _Stores,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an ids scope's turn in the mirror lists the whole history window again,
    reading every meeting transcript's instance once more: the stamp of its last complete
    listing is the mirror row's, since its namespace row's is never written."""
    listings = _in_mirror(monkeypatch)
    meeting_transcripts = "cloud_recording:read:meeting_transcript:admin"
    stores.scopes["zoom.us"] = f"{ZOOM_SCOPES} {PARTICIPANTS_SCOPE} {meeting_transcripts}"
    listed = _ids_source("zoom", [MEETING], ZOOM_KEY)
    world.sources = [
        dataclasses.replace(
            listed,
            config=listed.config | {"audience": "participants"},
            access=domain.MIRRORED_ACCESS,
        )
    ]
    _meeting_transcript(stores, "rec1", _ago(100))  # older than an incremental listing reads
    stores.instances.append({"uuid": "rec2", "start_time": _ago(3)})
    stores.recordings["rec2"] = _zoom_recording()
    asyncio.run(source_sync.run_sync())
    assert len(_copies(world)) == 2
    own = world.states[listed.source_id]
    assert own["state_value"] == stores.instances[1]["start_time"]
    stores.requests.clear()
    asyncio.run(source_sync.run_sync())
    assert not any("rec1" in r.url.path for r in stores.requests)
    assert world.states[listed.source_id]["state_value"] == own["state_value"]
    assert [ns for ns, *_ in listings.rows] == [MIRROR, MIRROR]


# ---- the listing --------------------------------------------------------------------------

BUSY = "permissions: another write held a stored copy; its list is written next turn"


@dataclasses.dataclass
class _ListWrites:
    """Each list rewrite the turn asked for, and the rewrites (by the order they are asked
    in) that answer `busy`."""

    asked: list[dict[str, access_list.AccessList]] = dataclasses.field(default_factory=list)
    busy: set[int] = dataclasses.field(default_factory=set)


@pytest.fixture
def list_writes(world: _World, mirrored: _Listings, monkeypatch: pytest.MonkeyPatch) -> _ListWrites:
    """List rewrites that land in the world's copies unless they answer `busy`."""
    found = _ListWrites()

    async def _write_lists(
        src: KnowledgeSource, changed: dict[str, access_list.AccessList]
    ) -> set[str]:
        if not changed:  # as `write_lists` answers it
            return set()
        busy = len(found.asked) in found.busy
        found.asked.append(dict(changed))
        if busy:
            return {"busy"}
        for uri, access in changed.items():
            if uri in world.docs:
                world.docs[uri]["access_json"] = access_list.to_json(access)
        return set()

    monkeypatch.setattr(source_sync_mirror, "write_lists", _write_lists)
    return found


def _own(world: _World) -> dict[str, Any]:
    """The turn's own state, under the mirror and the source's id."""
    return json.loads(world.states[SOURCE_ID]["detail"])


def _vouches(mirrored: _Listings) -> None:
    """Run a pass, which records one more listing row, with a start inside it."""
    rows, before = len(mirrored.rows), datetime.now(UTC)
    asyncio.run(source_sync.run_sync())
    assert len(mirrored.rows) == rows + 1
    assert before <= mirrored.rows[-1][2] <= datetime.now(UTC)


@pytest.mark.parametrize(
    ("refused", "reason"),
    [("download", "http_500"), ("participants", "participants_unreadable")],
)
def test_a_meeting_that_waits_leaves_the_turn_failed_and_still_vouching(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    refused: str,
    reason: str,
) -> None:
    """One meeting whose transcript or attendees the store does not answer this turn waits
    for the next; the other is written, and the row lands, since no stored list came from
    the read that failed. Fails when the row follows the error rather than the status."""
    world.sources = [_attendees_source()]
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(10)))
    store.add_meeting(USERS[0], store.meeting("m-2", _days_ago(12)))
    if refused == "download":
        store.broken.add("m-2")
    else:
        store.participants_status["m-2"] = 503
    _vouches(mirrored)
    own = _own(world)
    assert own["status"] == "failed" and own["error"]
    assert [wait[2] for wait in own["file_waits"].values()] == [reason]
    assert len(_copies(world)) == 1


def _rate_limited(store: RecordingStore, mp: pytest.MonkeyPatch) -> None:
    first_day = (datetime.now(UTC).date() - timedelta(days=29)).isoformat()
    store.rate_limited.add((ORDER[1], first_day))


def _tokens_refused(store: RecordingStore, mp: pytest.MonkeyPatch) -> None:
    store.page_size = 1
    for k in range(2):
        store.add_meeting(ORDER[1], store.meeting(f"m-1-{k}", _days_ago(12 + k)))
    store.expire[ORDER[1]] = recording_scope.PAGE_RESTARTS + 1


@pytest.mark.parametrize(
    ("cut", "status"),
    [
        (lambda store, mp: store.failing.add(ORDER[1]), "failed"),
        (_rate_limited, "rate_limited"),
        (_tokens_refused, "page_token_expired"),
        (lambda store, mp: _cut_after(mp, 2, store), "ok"),
    ],
    ids=["user-listing-lost", "rate-limited", "page-token-expired", "pass-bound"],
)
def test_a_turn_the_store_or_the_pass_cuts_short_still_vouches(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
    cut: Any,
    status: str,
) -> None:
    """A user listing that fails, the store's rate limit, page tokens it keeps refusing
    and the pass bound each end the walk short once it opened the store. A copy's list is
    its meeting's attendees, which no later read changes, so the turn vouches for its start
    all the same: the copies written so far and before keep being read, and a long
    backfill or a throttled account stays served."""
    world.sources = [_attendees_source()]
    store.add_meeting(ORDER[0], store.meeting("m-0", _days_ago(10)))
    cut(store, monkeypatch)
    _vouches(mirrored)
    own = _own(world)
    assert own["status"] == status and len(_copies(world)) == 1
    if status == "ok":
        assert own["error"] == "pass bound reached" and own["users_walked"] == 2


def _provider_removed(store: RecordingStore, src: KnowledgeSource) -> KnowledgeSource:
    return dataclasses.replace(src, config=src.config | {"provider": "meet"})


def _meeting_refused(store: RecordingStore, src: KnowledgeSource) -> KnowledgeSource:
    store.participants_status["m-2"] = 401  # read after m-1 is written
    return src


@pytest.mark.parametrize(
    ("refusal", "status", "written"),
    [(_meeting_refused, "credential_invalid", 1), (_provider_removed, "provider_removed", 0)],
    ids=["meeting-401", "provider"],
)
def test_a_meeting_refused_mid_turn_or_a_removed_provider_records_no_listing(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    refusal: Any,
    status: str,
    written: int,
) -> None:
    """A meeting the store answers 401 for once another was written, and a provider Loom
    no longer reads, each stop the source until an admin acts: no row lands, so its copies
    lapse with the last one."""
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(10)))
    store.add_meeting(USERS[0], store.meeting("m-2", _days_ago(12)))
    world.sources = [refusal(store, _attendees_source(scope="users", users=[USERS[0]]))]
    asyncio.run(source_sync.run_sync())
    assert _own(world)["status"] == status and len(_copies(world)) == written
    assert mirrored.rows == []


@pytest.mark.parametrize("owed", [("", "owed"), ("owed", "")], ids=["at-the-end", "at-the-read"])
def test_a_publication_owed_at_the_read_or_at_the_end_holds_the_listing_back(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
    owed: tuple[str, str],
) -> None:
    """A head owed when the copies are read is not among them, and one owed at the end was
    not published: either holds the row back, and the note says why."""
    answers = iter(owed)

    async def _owed(org: str, namespace: str, uri_suffix: str) -> str:
        return next(answers)

    monkeypatch.setattr(source_sync_recording.documents, "publications_owed", _owed)
    world.sources = [_attendees_source()]
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(10)))
    asyncio.run(source_sync.run_sync())
    assert mirrored.rows == [] and len(_copies(world)) == 1
    assert _own(world)["error"] == "publication: a write is not in ClickHouse yet"


def test_a_held_back_listing_s_note_leads_the_turn_s_error(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _owed(org: str, namespace: str, uri_suffix: str) -> str:
        return "owed"

    monkeypatch.setattr(source_sync_recording.documents, "publications_owed", _owed)
    world.sources = [_attendees_source()]
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(10)))
    store.broken.add("m-1")
    asyncio.run(source_sync.run_sync())
    own = _own(world)
    assert mirrored.rows == [] and own["status"] == "failed"
    assert own["error"].startswith("publication: a write is not in ClickHouse yet; ")


def test_a_list_left_unwritten_leads_the_error_of_a_turn_a_meeting_left_failed(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    list_writes: _ListWrites,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The state of a turn with an error shows the error alone. Fails when the note goes
    among the notes: the turn would hold the row back and its state would not say why.
    Two batches left unwritten name it once."""
    world.sources = [_attendees_source()]
    for k in range(3):
        store.add_meeting(USERS[0], store.meeting(f"m-{k}", _days_ago(10 + k)))
    store.broken.add("m-2")
    asyncio.run(source_sync.run_sync())
    assert len(mirrored.rows) == 1 and len(_copies(world)) == 2
    monkeypatch.setattr(source_sync_mirror, "REWRITE_BATCH", 1)
    list_writes.busy = {0, 1}
    world.sources = [_attendees_source(audience_groups=["leads@example.com"])]
    asyncio.run(source_sync.run_sync())
    own = _own(world)
    assert len(mirrored.rows) == 1 and own["status"] == "failed"
    assert own["error"].startswith(f"{BUSY}; ") and own["error"].count(BUSY) == 1


@pytest.mark.parametrize(
    ("owed", "busy", "why"),
    [("owed", set(), "publication: a write is not in ClickHouse yet"), ("", {0}, BUSY)],
    ids=["publication-owed", "list-unwritten"],
)
def test_the_note_that_holds_the_listing_back_leads_the_turn_s_notes(
    world: _World,
    mirrored: _Listings,
    list_writes: _ListWrites,
    monkeypatch: pytest.MonkeyPatch,
    owed: str,
    busy: set[int],
    why: str,
) -> None:
    """Ahead of three meetings' notes, so the state's 200-character cut keeps it."""
    src = dataclasses.replace(_attendees_source(), mirror=MIRROR)
    old = access_list.AccessList(emails=("host@example.com",), groups=("old@example.com",))
    copies = [
        {"source_uri": f"zoom:m-{k}#{SOURCE_ID}", "access_json": access_list.to_json(old)}
        for k in range(3)
    ]

    async def _every_copy(org: str, namespace: str, tag: str, **_: Any) -> list[dict[str, str]]:
        return copies

    async def _owed(org: str, namespace: str, uri_suffix: str) -> str:
        return owed

    monkeypatch.setattr(source_sync_recording.source_store, "every_copy", _every_copy)
    monkeypatch.setattr(source_sync_recording.documents, "publications_owed", _owed)
    list_writes.busy = busy
    result = source_sync.TurnResult()
    result.note = "; ".join(
        f"m-{k}: its transcript could not be converted; it is read again next turn"
        for k in range(3)
    )
    turn = source_sync_recording._vouch(src, tuple(GROUPS), datetime.now(UTC), result, "")
    asyncio.run(turn)
    assert mirrored.rows == [] and result.status == "ok"
    assert result.state_error.startswith(f"{why}; m-0: ")


def test_the_lists_are_read_sequentially_and_compared_a_batch_at_a_time(
    world: _World,
    mirrored: _Listings,
    list_writes: _ListWrites,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """250 stored copies are compared with the storage authority's lists in three
    statements of at most 100 addresses, from a read of every copy that no replica behind
    the last turn answers."""
    src = dataclasses.replace(_attendees_source(), mirror=MIRROR)
    world.sources = [src]
    old = access_list.AccessList(emails=("host@example.com",), groups=("old@example.com",))
    copies = [
        {"source_uri": f"zoom:m-{k:03d}#{SOURCE_ID}", "access_json": access_list.to_json(old)}
        for k in range(250)
    ]
    sequential: list[bool] = []
    compared: list[int] = []

    async def _every_copy(org: str, namespace: str, tag: str, **_: Any) -> list[dict[str, str]]:
        assert (namespace, tag) == (MIRROR, domain.source_id_tag(SOURCE_ID))
        sequential.append(sequential_reads_active())
        return copies

    async def _committed(org: str, namespace: str, uris: list[str]) -> dict[str, str]:
        compared.append(len(uris))
        return {}

    monkeypatch.setattr(source_sync_recording.source_store, "every_copy", _every_copy)
    monkeypatch.setattr(source_sync_recording.documents, "committed_lists", _committed)
    started = datetime.now(UTC)
    result = source_sync.TurnResult()
    asyncio.run(source_sync_recording._vouch(src, tuple(GROUPS), started, result, ""))
    assert sequential == [True] and compared == [100, 100, 50]
    assert [len(asked) for asked in list_writes.asked] == [100, 100, 50]
    assert mirrored.rows == [(MIRROR, SOURCE_ID, started)]


def test_a_source_removed_before_the_row_lands_no_listing(
    world: _World,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = dataclasses.replace(_attendees_source(), mirror=MIRROR)

    async def _gone(src: KnowledgeSource) -> None:
        raise source_sync.SourceGone("acme/team/calls")  # a namespace erasure ran meanwhile

    monkeypatch.setattr(source_sync, "require_current", _gone)
    turn = source_sync_recording._vouch(
        src, tuple(GROUPS), datetime.now(UTC), source_sync.TurnResult(), ""
    )
    with pytest.raises(source_sync.SourceGone):
        asyncio.run(turn)
    assert mirrored.rows == []


# ---- the gate and the opt-out ----------------------------------------------------------------


def test_an_unread_opt_out_list_blocks_the_turn_before_the_store_is_asked(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn whose gate could not read the namespace's opt-out list lists,
    writes, retires or moves its walk."""
    world.sources = [_attendees_source()]
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(2)))
    asyncio.run(source_sync.run_sync())
    own, copies = world.states[SOURCE_ID], _copies(world)
    blocked: list[tuple[str, ...]] = []
    block = source_sync.TurnResult.block

    def _blocked(self: source_sync.TurnResult, b: Any) -> None:
        blocked.append(b.found)
        block(self, b)

    monkeypatch.setattr(source_sync.TurnResult, "block", _blocked)
    lists = _Lists(monkeypatch, unreadable=True)
    store.add_meeting(USERS[1], store.meeting("m-2", _days_ago(1)))
    store.requests.clear()
    mirrored.rows.clear()
    world.upserts.clear()
    asyncio.run(source_sync.run_sync(full=True))
    assert blocked == [("optout_unreadable",)] and lists.reads == 1
    assert store.requests == [] and world.upserts == [] and mirrored.rows == []
    assert _copies(world) == copies and world.states[SOURCE_ID] == own
    assert json.loads(world.states[NAME]["detail"])["status"] == "blocked"


def test_the_opt_out_list_is_read_once_a_turn_by_the_gate_and_the_summary_alike(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lists = _Lists(monkeypatch)  # it names nobody at this meeting: the summary is written
    store.scopes += f" {SUMMARY_SCOPES}"
    world.sources = [_attendees_source(summaries=True)]
    started = _days_ago(1)
    store.add_meeting(USERS[0], store.meeting("m-1", started))
    store.add_summary(USERS[0], "m-1", started, "## Decisions\n\nShip it.")
    asyncio.run(source_sync.run_sync())
    assert len(_copies(world)) == 2 and lists.reads == 1


def test_a_covered_participant_reads_participant_and_stays_on_the_copy_s_list(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the opt-out relabel takes a covered person off the copy's access list,
    or leaves their name in the copy: the list says who may read it, not who is named."""
    _Lists(monkeypatch)
    store.participants.append({"id": "p-3", "name": COVERED_NAME, "user_email": COVERED_EMAIL})
    store.texts = {
        "m-1": (
            f"WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n{COVERED_NAME}: We keep the hash join.\n\n"
            "00:00:05.000 --> 00:00:08.000\nAda North: Then the migration goes first.\n"
        )
    }
    world.sources = [_attendees_source()]
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(2)))
    asyncio.run(source_sync.run_sync())
    ((uri, copy),) = _copies(world).items()
    turn_map = world.turn_maps[uri]
    assert [t.speaker for t in turn_map.turns] == [OPTED_OUT_LABEL, "Ada North"]
    stored = f"{copy['content']} {copy['metadata']} {turn_map}"
    assert COVERED_NAME not in stored and COVERED_EMAIL not in stored
    assert "We keep the hash join." in copy["content"]
    assert COVERED_EMAIL in access_list.from_json(copy["access_json"]).emails


def test_a_document_rule_set_after_the_add_keeps_its_meeting_out_at_the_next_turn(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`set_rules` stores a mirrored copy's document rule at the address the copy is
    stored at, the source's suffix included, and removes the copy: the next listing of
    its meeting matches the rule before anything is read of it."""
    world.sources = [_attendees_source()]
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(2)))
    asyncio.run(source_sync.run_sync())
    ((uri, _),) = _copies(world).items()
    rules_in_force(monkeypatch, "recording", ("document", {"address": uri}))
    del world.docs[uri]
    store.requests.clear()
    world.upserts.clear()
    asyncio.run(source_sync.run_sync(full=True))
    assert world.upserts == [] and _copies(world) == {}
    assert store.downloads() == []
    assert not any(r.url.path.startswith("/v2/past_meetings/") for r in store.requests)
    assert json.loads(world.states[SOURCE_ID]["detail"])["kept_out"] == {"r_1": {"m-1": ANY}}


def test_removing_one_of_two_attendees_sources_retires_its_copies_alone(
    world: _World,
    store: RecordingStore,
    mirrored: _Listings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the retirement of a removed attendees source reaches the copy another
    source of the namespace keeps of the same meeting in the one mirror, or stops that
    source's listing vouching for its copy."""
    leads = _attendees_source(
        name="leads-calls", source_id="id-leads-calls", audience_groups=["leads@example.com"]
    )
    world.sources = [_attendees_source(), leads]
    store.add_meeting(USERS[0], store.meeting("m-1", _days_ago(2)))
    asyncio.run(source_sync.run_sync())
    kept = {u: d for u, d in _copies(world).items() if u.endswith(f"#{SOURCE_ID}")}
    assert len(kept) == 1 and len(_copies(world)) == 2
    # The removal: the row goes inactive, and the mirror's retirement queue holds its entry.
    world.sources[1] = dataclasses.replace(leads, active=False, pending_delete=True)
    entry = retirement_queue.Retirement(ORG, NS, leads.name, leads.source_id, leads.kind, MIRROR)
    cleared: list[str] = []

    async def _pending(item: retirement_queue.Retirement) -> bool:
        return item.source_id not in cleared

    async def _write(item: retirement_queue.Retirement, *, pending: bool) -> None:
        cleared.append(item.source_id)

    async def _no_erasure(org: str, namespace: str, **_: Any) -> None:
        return None

    monkeypatch.setattr(retirement_queue, "pending", _pending)
    monkeypatch.setattr(retirement_queue, "write", _write)
    monkeypatch.setattr(app, "_require_no_erasure", _no_erasure)
    now = time.monotonic()
    run = source_sync.Pass(budget=PassBudget(started=now, stop_after=now + 600), left=100)
    asyncio.run(source_retirements._retire(entry, run, source_retirements.Expired()))
    assert cleared == [leads.source_id] and _copies(world) == kept
    mirrored.rows.clear()
    asyncio.run(source_sync.run_sync())
    assert _copies(world) == kept
    assert [(ns, sid) for ns, sid, _ in mirrored.rows] == [(MIRROR, SOURCE_ID)]
    (copy,) = kept.values()
    assert access_list.from_json(copy["access_json"]).groups == tuple(GROUPS)
