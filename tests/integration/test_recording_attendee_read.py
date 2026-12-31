"""A recording source whose audience is each meeting's attendees, on a server that
requires sign-in: its sync passes run in this process (`source_sync.run_sync`) over the
meeting store fake (`tests/fixtures/recording_store.py`) and the deployment's stores,
with no listing seeded, and the reads go over HTTP. The turn records the source's
listing, so a meeting's attendee finds its copy and reads it, while a reader of the
namespace who did not attend finds nothing and reads it as an address never written. A
turn whose start is past `knowledge_source_acl_stale_seconds` leaves the attendee reading
nothing until a turn on the real clock records the listing again, and a turn where one
meeting's attendees do not read records it all the same. A first turn whose token the
store refuses, and one of an account over its user bound, record no listing.

Skips on a server without sign-in and runs in CI's auth-on step."""

from __future__ import annotations

import dataclasses
import json
import os
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.fixtures.recording_store import SCOPES, RecordingStore
from tests.integration import _in_process
from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._resources import (
    auth_on_sync,
    mirrored_sources_on,
    seed_namespaces,
    unique_org,
)

NS = "meetings"
NAME = "team-calls"
HOST, ATTENDEE, OUTSIDER = "ada", "grace", "ben"
GROUP = "leads@example.com"
PARTICIPANTS_SCOPE = "meeting:read:list_past_participants:admin"
# One second past the default `knowledge_source_acl_stale_seconds`, and a turn's bound here.
BEHIND_S, TURN_S = 3601, 120
ZOOM_KEY = json.dumps({"account_id": "acc", "client_id": "zc", "client_secret": "zs"})
VTT = """WEBVTT

1
00:00:01.000 --> 00:00:04.000
Ada: The {word} rollout waits for the index rebuild.
"""


def _email(name: str) -> str:
    return f"{name}@example.com"


def _days_ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclasses.dataclass
class _World:
    """The org, a session for each of its people, the source and the meeting store."""

    base: str
    mint: Any
    ch_client: Any
    org: str
    store: RecordingStore
    word: str = dataclasses.field(default_factory=lambda: f"tern{uuid.uuid4().hex[:8]}")

    def person(self, name: str) -> str:
        return self.mint(
            org=self.org,
            namespaces=[NS],
            roles=["viewer"],
            subject=name,
            is_service_account=False,
            session_id=uuid.uuid4().hex,
            ttl_seconds=1800,
        )

    async def post(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(base_url=self.base, timeout=60) as client:
            r = await client.post(
                f"/v1/{op}",
                json={"org": self.org, "namespace": NS, **body},
                headers={"Authorization": f"Bearer {token}", "X-Loom-Session-Protection": "v1"},
            )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        return r.json()

    async def found(self, token: str) -> list[str]:
        """The addresses a search of the namespace for the meeting's word answers."""
        body = {"query": self.word, "namespace_scope": "this", "top_k": 10}
        return [
            h["source_uri"] for h in (await self.post(token, "knowledge.search", body))["results"]
        ]

    def listing_age_s(self, source_id: str) -> float | None:
        """How long ago the start the source's last listing row carries was, in seconds;
        None when no turn recorded one."""
        rows = self.ch_client.query(
            "SELECT toUnixTimestamp64Milli(started_at) FROM loom.knowledge_source_listings "
            "FINAL WHERE org = {org:String} AND source_id = {sid:String}",
            parameters={"org": self.org, "sid": source_id},
        ).result_rows
        return time.time() - rows[0][0] / 1000 if rows else None


@pytest.fixture
def world(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_World]:
    """A signed-in deployment's org whose people have verified addresses, the meeting store
    fake answering this process's store calls, and mirrored sources on here."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    if not auth_on_sync(control_plane_url):
        pytest.skip("a mirrored copy is served only with sign-in")
    from server.clients import recording
    from server.knowledge.app import sources as source_ops
    from server.settings import settings

    assert settings.auth_actually_required(), "Run the recording reads in the auth-on profile"
    org = unique_org("rec-attendee")
    seed_namespaces(
        ch_client,
        [
            {
                "org": org,
                "namespace": f"person-{name}",
                "owner_email": name,
                "contact_email": _email(name),
                "password_hash": "",
            }
            for name in (HOST, ATTENDEE, OUTSIDER)
        ],
    )
    store = RecordingStore(scopes=f"{SCOPES} {PARTICIPANTS_SCOPE}")
    store.add_user("u-host", _email(HOST))
    store.participants = [{"id": "p-1", "name": "Grace", "user_email": _email(ATTENDEE)}]
    client = httpx.AsyncClient(transport=httpx.MockTransport(store.answer))
    monkeypatch.setattr(recording, "get_client", lambda: client)
    monkeypatch.setattr(source_ops, "credential_of", lambda src, *, warn=True: ZOOM_KEY)
    mirrored_sources_on(monkeypatch)
    w = _World(control_plane_url, mint_test_token, ch_client, org, store)
    store.vtt = VTT.format(word=w.word)
    yield w


async def _register(w: _World, *, scope: str = "users") -> str:
    """A participants-audience source of the namespace reading the host's meetings, or with
    `scope="account"` the whole account's, as an add stores it; its id."""
    from server.knowledge.domain import recording_scope
    from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
    from server.knowledge.store import sources

    sent: dict[str, Any] = {
        "provider": "zoom",
        "scope": scope,
        "backfill_days": 30,
        "audience": "participants",
        "audience_groups": [GROUP],
    }
    if scope == "users":
        sent["users"] = [_email(HOST)]
    source_id = str(uuid.uuid4())
    await sources.insert_source(
        KnowledgeSource(
            org=w.org,
            namespace=NS,
            name=NAME,
            kind="recording",
            source_id=source_id,
            created_at=datetime.now(UTC).replace(microsecond=0),
            config=recording_scope.stored(recording_scope.parse(sent)[0]),
            credential_enc="sealed-elsewhere",
            access=MIRRORED_ACCESS,
            active=True,
        )
    )
    return source_id


async def _pass(w: _World) -> None:
    from server.knowledge.app.source_sync import run_sync

    await run_sync(org=w.org, namespace=NS, only=NAME)


class _Behind(datetime):
    """The clock of a turn that started past the listing bound."""

    @classmethod
    def now(cls, tz: Any = None) -> Any:
        return datetime.now(tz) - timedelta(seconds=BEHIND_S)


async def test_the_turn_s_listing_lets_each_attendee_read_the_meeting(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the real turn records no listing (no attendee reads the copy), when a
    reader of the namespace who did not attend finds or reads it, when a listing past the
    bound still serves it, or when one meeting whose attendees do not read keeps the turn
    from vouching for the others."""
    from server.clients import recording
    from server.knowledge.app import source_sync_recording

    w = world
    meeting = f"https://api.zoom.us/v2/meetings/{recording.uuid_path('m-1')}/recordings"
    attendee, outsider = w.person(ATTENDEE), w.person(OUTSIDER)
    w.store.add_meeting(_email(HOST), w.store.meeting("m-1", _days_ago(10)))
    async with _in_process.stores():
        source_id = await _register(w)
        await overrides_adopted()  # every process reads the namespace's sources again
        never_written = await w.post(outsider, "knowledge.get", {"source_uri": meeting})

        await _pass(w)
        assert _aged(w, source_id, 0)
        await eventually(lambda: _finds(w, attendee, [meeting]), max_wait=45, interval=1)
        got = await w.post(attendee, "knowledge.get", {"source_uri": meeting})
        assert got["found"] and w.word in json.dumps(got)
        assert await w.found(outsider) == []
        # The whole answer, so no field of it tells the copy exists.
        hidden = await w.post(outsider, "knowledge.get", {"source_uri": meeting})
        assert hidden == never_written and hidden["found"] is False

        # A turn whose start is past the bound vouches for nothing the reads accept.
        monkeypatch.setattr(source_sync_recording, "datetime", _Behind)
        await _pass(w)
        monkeypatch.setattr(source_sync_recording, "datetime", datetime)
        assert _aged(w, source_id, BEHIND_S)
        await eventually(lambda: _finds(w, attendee, []), max_wait=45, interval=1)

        # The next turn on the real clock serves the copy again, though a second
        # meeting's attendees do not read and the turn ends failed.
        w.store.add_meeting(_email(HOST), w.store.meeting("m-2", _days_ago(1)))
        w.store.participants_status["m-2"] = 503
        await _pass(w)
        assert _aged(w, source_id, 0)
        await eventually(lambda: _finds(w, attendee, [meeting]), max_wait=45, interval=1)


def _aged(w: _World, source_id: str, behind_s: float) -> bool:
    """Whether the source's last listing row carries a start `behind_s` before a turn
    of this test began."""
    age = w.listing_age_s(source_id)
    return age is not None and behind_s <= age < behind_s + TURN_S


async def _finds(w: _World, token: str, expected: list[str]) -> bool:
    return await w.found(token) == expected


@pytest.mark.parametrize("refusal", ["token", "too_many_users"])
async def test_a_first_turn_that_stops_the_source_records_no_listing(
    world: _World, monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """Fails when a turn that ends `credential_invalid` or `too_many_users` lands a
    listing row, which would let the copies be read while the source is stopped."""
    from server.settings import settings

    w = world
    w.store.add_meeting(_email(HOST), w.store.meeting("m-1", _days_ago(10)))
    if refusal == "token":
        w.store.token_status = 401
    else:
        w.store.add_user("u-other", _email(OUTSIDER))
        monkeypatch.setattr(settings, "knowledge_recording_account_max_users", 1)
    async with _in_process.stores():
        source_id = await _register(w, scope="users" if refusal == "token" else "account")
        await _pass(w)
    assert w.listing_age_s(source_id) is None
