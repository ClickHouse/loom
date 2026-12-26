"""Which composers say a participant's email is verified (`Participant.email_verified`),
the only email that keys a participant: a chat member's that the workspace's member
directory says the member confirmed, and a meeting store's row that carries the store's
user id; never an unconfirmed directory email, an uploaded transcript's, a meeting
export's or a guest row's."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime

import pytest

from server.clients import slack as slack_client
from server.core import keyed_hash
from server.knowledge.app import discussion_writes
from server.knowledge.app.source_sync_recording import _participants_of
from server.knowledge.app.source_sync_slack import _Users
from server.knowledge.domain import slack
from server.knowledge.domain.slack import Person, Rendered
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.transcript_upload import parse_transcript_json, upload_turn_map
from server.knowledge.domain.transcripts import drive_export_turn_map
from server.memory.app import person_identity
from server.memory.domain.person_identity import email_keys
from tests.unit.test_drive_transcript_turns import MARKERS
from tests.unit.test_person_identify import World

AT = datetime(2026, 12, 3, 14, 2, tzinfo=UTC)
ANA, BEN, CY = "U0123ABCD", "U0123ABCE", "U0123ABCF"
CHAT = KnowledgeSource(org="acme", namespace="eng", name="chat", kind="slack", source_id="s1")


def _channel_day(people: Mapping[str, Person]) -> Rendered:
    """A channel-day with one message of each of `people`, in order."""
    messages = [
        {"type": "message", "ts": slack.ts_of(AT.replace(minute=n)), "user": m, "text": "ok"}
        for n, m in enumerate(people)
    ]
    out = slack.render(
        messages,
        item_type="slack_channel_day",
        channel_id="C0123ABCD",
        channel_name="design",
        team_url="https://acme.example.com/",
        thread_ts="",
        people=people,
    )
    assert out is not None
    return out


def test_a_chat_member_s_confirmed_directory_email_is_verified() -> None:
    out = _channel_day(
        {
            ANA: Person(ANA, "Ana Lima", "ana@example.com", email_verified=True),
            BEN: Person(BEN, "Ben Ode"),
            CY: Person(CY, "Cy Park", "ana@example.com"),
        }
    )
    assert [(p.email, p.email_verified) for p in out.turn_map.participants] == [
        ("ana@example.com", True),
        ("", False),
        ("ana@example.com", False),
    ]


async def test_an_unconfirmed_directory_email_is_unverified_and_keys_no_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The directory answers Cy's profile with Ana's address, which Cy never confirmed: Cy
    is not verified and gets no key of Ana's, while Ana's confirmed address keys her."""
    answers = {
        member: slack_client.SlackUser(
            member, name, "ana@example.com", is_bot=False, deleted=False, email_confirmed=confirmed
        )
        for member, name, confirmed in ((ANA, "Ana Lima", True), (CY, "Cy Park", False))
    }

    async def user_info(_token: str, member: str) -> slack_client.SlackUser:
        return answers[member]

    async def opened() -> bool:
        return True

    monkeypatch.setattr(slack_client, "user_info", user_info)
    monkeypatch.setattr(person_identity, "identities_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    World(monkeypatch)  # no record links either member
    users = _Users("T0123ABCD", frozenset({"users:read", "users:read.email"}), "token")
    people = await users.resolve({ANA, CY})
    assert {m: p.email_verified for m, p in people.items()} == {ANA: True, CY: False}
    [tm] = await discussion_writes.stamp(CHAT, [_channel_day(people).turn_map])
    assert [(p.store_id, p.email_verified, p.person_keys) for p in tm.participants] == [
        (ANA, True, email_keys(CHAT.org, ["ana@example.com"])),
        (CY, False, ()),
    ]
    # Without the email scope no email is answered, so none is verified.
    bare = await _Users("T0123ABCD", frozenset({"users:read"}), "token").resolve({ANA})
    assert (bare[ANA].email, bare[ANA].email_verified) == ("", False)


def test_a_meeting_store_row_is_verified_only_with_the_stores_user_id() -> None:
    people = _participants_of(
        [
            {"id": "u1", "name": "Ana Lima", "user_email": "Ana@Example.com"},
            {"id": "", "name": "Guest", "user_email": "guest@example.org"},
            {"id": "u3", "name": "Ben Ode", "user_email": ""},
        ]
    )
    assert [(p.email, p.store_id, p.email_verified) for p in people] == [
        ("ana@example.com", "u1", True),
        ("guest@example.org", "", False),
        ("", "u3", False),
    ]


def test_a_signed_in_row_is_kept_over_a_guest_row_of_the_same_email() -> None:
    people = _participants_of(
        [
            {"id": "", "name": "Ana (guest)", "user_email": "ana@example.com"},
            {"id": "", "name": "Ben Ode", "user_email": ""},
            {"id": "u1", "name": "Ana Lima", "user_email": "ana@example.com"},
            {"id": "u2", "name": "ben ode", "user_email": ""},
            {"id": "u3", "name": "Ana L.", "user_email": "ana@example.com"},
        ]
    )
    assert [(p.name, p.store_id, p.email_verified) for p in people] == [
        ("Ana Lima", "u1", True),
        ("ben ode", "u2", False),
    ]


def test_an_uploaded_transcripts_emails_stay_unverified() -> None:
    doc = {
        "participants": [{"name": "Ana Lima", "email": "ana@example.com"}],
        "turns": [
            {"speaker": "Ana Lima", "start": 0, "end": 5, "text": "Ship it."},
            {
                "speaker": "Bo",
                "speaker_email": "bo@example.com",
                "start": 5,
                "end": 9,
                "text": "Ok.",
            },
        ],
    }
    tm = upload_turn_map(parse_transcript_json(json.dumps(doc).encode()), threshold=0.5).turn_map
    assert [(p.email, p.email_verified) for p in tm.participants] == [
        ("ana@example.com", False),
        ("bo@example.com", False),
    ]


def test_a_meeting_exports_attendees_carry_nothing_to_verify() -> None:
    tm = drive_export_turn_map(MARKERS, item_time=AT)
    assert tm is not None and tm.participants
    assert all((p.email, p.store_id, p.email_verified) == ("", "", False) for p in tm.participants)
