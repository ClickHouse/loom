"""Which composers say a participant's email is verified (`Participant.email_verified`),
the only email that keys a participant: a chat member's from the workspace's member
directory and a meeting store's row that carries the store's user id; never an uploaded
transcript's, a meeting export's or a guest row's."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from server.knowledge.app.source_sync_recording import _participants_of
from server.knowledge.domain import slack
from server.knowledge.domain.slack import Person
from server.knowledge.domain.transcript_upload import parse_transcript_json, upload_turn_map
from server.knowledge.domain.transcripts import drive_export_turn_map
from tests.unit.test_drive_transcript_turns import MARKERS

AT = datetime(2026, 12, 3, 14, 2, tzinfo=UTC)
ANA, BEN = "U0123ABCD", "U0123ABCE"


def test_a_chat_member_s_directory_email_is_verified() -> None:
    people = {ANA: Person(ANA, "Ana Lima", "ana@example.com"), BEN: Person(BEN, "Ben Ode")}
    messages = [
        {"type": "message", "ts": slack.ts_of(AT), "user": ANA, "text": "ship it?"},
        {"type": "message", "ts": slack.ts_of(AT.replace(minute=3)), "user": BEN, "text": "yes"},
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
    assert [(p.email, p.email_verified) for p in out.turn_map.participants] == [
        ("ana@example.com", True),
        ("", False),
    ]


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
