"""Person identities stamped at a sync write on the real schema, in this process
(tests/fixtures/person_identities.json): a chat thread rendered from the workspace's
member directory, a meeting map and a tracker issue store the person key of the email
they share, in the participants and in the row's `person_keys` column. The chat member
and the tracker author whose own ids key a person record of their source's identity
stream get that record's keys; a record holding names only, a record another origin
keyed by the same id, an unconfirmed directory email, an unverified email and a name
alone give nothing. The speaker preview's identity lookup then finds the chat member and
the tracker author by their own ids. Nothing is stamped while a live replica runs a build
before PERSON_IDENTITY_MIGRATION.

The gate reads heartbeat rows the test gives `instances.read_live`: a stale replica's row
written to the shared table would close every fleet gate of the deployment for its live
window.

A defect these fail on: a bind the server refuses (the kinds, the keys), a store id read
that leaves out the origin, the namespace or the history window, person keys that differ
from the ones the record writer stores for the same email, keys the participants JSON or
the `person_keys` column drops, a tracker author's id the lookup does not answer by its
kind, and a gate that stamps before every replica runs the migration.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import instances, keyed_hash
from server.knowledge.app import item_links_write, native_write
from server.knowledge.domain import slack
from server.knowledge.domain.discussion import Participant, TurnMap
from server.knowledge.domain.kinds import linear
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import discussion_turns, documents, speaker_matches
from server.knowledge.store.speaker_matches import IdentifiedId
from server.memory.app import entity_records, person_identity
from server.memory.domain.entity_kinds import EntitySpec, record_input
from server.memory.domain.person_identity import PERSON_IDENTITY_MIGRATION, email_keys
from server.memory.domain.provenance import cli_actor, pipeline_actor
from tests.integration import _in_process, _speakers
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

FIXTURE = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "person_identities.json").read_text()
)
NS, KIND = FIXTURE["namespace"], FIXTURE["kind"]
SPEC = EntitySpec.model_validate(FIXTURE["spec"])
ACTOR = cli_actor("entity-import")
Beat = Callable[..., None]


@pytest.fixture
def heartbeats(monkeypatch: pytest.MonkeyPatch) -> Iterator[Beat]:
    """Call it with each live replica's schema version: the heartbeat rows the fleet gate
    reads, its kept answers dropped. The link writers' gate stays open (its own tests
    check it), and a test entity hash key is set, so no case draws the deployment's."""
    rows: list[dict[str, Any]] = []

    async def read_live(_ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        return list(rows)

    async def opened(*_: Any) -> bool:
        return True

    def beat(*versions: int) -> None:
        rows[:] = [
            {"instance_id": f"replica-{n}", "schema_version": v} for n, v in enumerate(versions)
        ]
        instances._fleet.clear()

    monkeypatch.setattr(instances, "read_live", read_live)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    beat(instances.schema_version())
    yield beat
    instances._fleet.clear()


def _register(ch_client: Any, org: str) -> None:
    ch_client.insert(
        "loom.namespace_ontology",
        [[org, NS, "entity_type", KIND, "accepted", SPEC.model_dump_json()]],
        column_names=["org", "namespace", "kind", "name", "status", "entity_spec"],
    )


async def _put_records(org: str) -> None:
    for r in FIXTURE["records"]:
        record = record_input(
            org, KIND, SPEC, key=r["key"], names=r["names"], match_values=r.get("match_values")
        )
        out = await entity_records.put_records(
            org, NS, KIND, r["origin"], [record], actor=ACTOR, source_class="external"
        )
        assert out.written == 1, out


async def _chat_thread(org: str) -> str:
    """A thread with one message of each member, rendered and written as the chat sync
    writes one; its address."""
    people = {
        m["store_id"]: slack.Person(
            m["store_id"], m["name"], m["email"], email_verified=m["email_verified"]
        )
        for m in FIXTURE["chat_members"]
    }
    ts = slack.ts_of(_speakers.START)
    messages = [
        {
            "type": "message",
            "ts": slack.ts_of(_speakers.START + timedelta(minutes=n)),
            "thread_ts": ts,
            "user": member,
            "text": f"note {n} on the launch checklist",
        }
        for n, member in enumerate(people)
    ]
    return await _speakers.rendered_thread(
        replace(_speakers.source(org, NS, "chat", "slack"), identity_stream=True),
        messages,
        people,
        team="T0123ABCD",
        channel="C0123ABCD",
        channel_name="launch",
    )


async def _meeting(org: str) -> str:
    src = _speakers.source(org, NS, "calls", "recording")
    participants = [
        Participant(p["name"], p["email"], p["store_id"], email_verified=p["email_verified"])
        for p in FIXTURE["meeting_participants"]
    ]
    lines = [(p.name, f"point {n} of the review") for n, p in enumerate(participants)]
    return await _speakers.meeting(src, "Launch review", lines, participants)


async def _tracker_issue(org: str) -> str:
    """An issue the first tracker author opened and the second answered, built and written
    as the tracker's sync writes one; its address."""
    src = _speakers.source(org, NS, "tracker", "linear")
    issues = [{"type": "workspace", "include": ["issues"]}]
    src = replace(src, items=issues, identity_stream=True)
    opener, other = (
        {"id": a["store_id"], "displayName": a["name"], "app": False}
        for a in FIXTURE["tracker_authors"]
    )
    at = _speakers.START.isoformat().replace("+00:00", "Z")
    node = {
        "id": "c0000003-cccc-4ccc-8ccc-000000000003",
        "identifier": "ENG-7",
        "title": "Launch checklist",
        "description": "The launch checklist needs an owner.",
        "url": "https://tracker.example.com/acme/issue/ENG-7",
        "createdAt": at,
        "updatedAt": at,
        "team": {"id": "d0000004-dddd-4ddd-8ddd-000000000004", "key": "ENG", "name": "Eng"},
        "state": {"name": "In Progress", "type": "started"},
        "creator": opener,
        "labels": {"nodes": []},
    }
    comment = {
        "id": "e0000005-eeee-4eee-8eee-000000000005",
        "body": "I can take it.",
        "url": "https://tracker.example.com/acme/comment/5",
        "createdAt": at,
        "user": other,
    }
    doc = linear.issue_document(
        "9a8b7c6d-0000-4000-8000-000000000000", node, [comment], revision=at, max_bytes=1 << 20
    )
    assert doc is not None
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await native_write.write_native(src, doc) == "written"
    return doc.source_uri


async def _stored(ch_client: Any, org: str, uri: str) -> tuple[TurnMap, list[str]]:
    """The map stored at the document's live revision, and its row's `person_keys`."""
    doc = await documents.get_one(org, NS, uri)
    assert doc is not None
    key = (NS, uri, doc.revision)
    tm = (await discussion_turns.turn_maps_many(org, [key], with_turns=False))[key]
    [(keys,)] = ch_client.query(
        "SELECT person_keys FROM loom.discussion_turns FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String} AND revision = {rev:UInt64}",
        parameters={"org": org, "ns": NS, "uri": uri, "rev": doc.revision},
    ).result_rows
    return tm, list(keys)


def _keys(p: Participant) -> tuple[str, bool, tuple[str, ...]]:
    return p.store_id, p.email_verified, p.person_keys


async def test_a_chat_thread_a_meeting_and_an_issue_store_the_keys_of_the_email_they_share(
    ch_client: Any, heartbeats: Beat
) -> None:
    org = unique_org("person-identities")
    _register(ch_client, org)
    async with _in_process.stores():
        await _put_records(org)
        chat, chat_keys = await _stored(ch_client, org, await _chat_thread(org))
        meeting, meeting_keys = await _stored(ch_client, org, await _meeting(org))
        issue, issue_keys = await _stored(ch_client, org, await _tracker_issue(org))
        [shared] = email_keys(org, ["ada@example.com"])
        found = await speaker_matches.identified_ids(org, [NS], [shared], limit_by=10)
    ada = email_keys(org, ["ada@example.com", "ada.ruiz@example.org"])
    # The directory's confirmed email and the member's own stream record; a record with
    # names only, another origin's record of the same id and an unconfirmed email that
    # is Ada's give nothing.
    assert [_keys(p) for p in chat.participants] == [
        ("U01ADA", True, ada),
        ("U02NAMES", False, ()),
        ("U03BEA", False, ()),
        ("U04CY", False, ()),
    ]
    assert chat_keys == list(ada)
    # A meeting store's user id links nothing; a guest's email is unverified.
    assert [_keys(p) for p in meeting.participants] == [
        ("meeting-user-1", True, (shared,)),
        ("", False, ()),
        ("", False, ()),
    ]
    assert meeting_keys == [shared]
    assert shared in chat_keys
    # The opener's own stream record links the shared email; the record of the other
    # author, which holds Ada's name alone, links nothing.
    opener, other = (a["store_id"] for a in FIXTURE["tracker_authors"])
    assert [_keys(p) for p in issue.participants] == [
        (opener, False, (shared,)),
        (other, False, ()),
    ]
    assert issue_keys == [shared]
    # The preview finds each participant that holds the key by its own id and kind; the
    # meeting store's user id is no upstream author id.
    assert found == [
        IdentifiedId(NS, "linear", opener, (shared,)),
        IdentifiedId(NS, "slack", "U01ADA", (shared,)),
    ]


async def test_nothing_is_stamped_while_a_replica_runs_an_older_build(
    ch_client: Any, heartbeats: Beat
) -> None:
    org = unique_org("person-identities-gate")
    _register(ch_client, org)
    heartbeats(instances.schema_version(), PERSON_IDENTITY_MIGRATION - 1)
    async with _in_process.stores():
        await _put_records(org)
        assert await person_identity.identities_open() is False
        chat, chat_keys = await _stored(ch_client, org, await _chat_thread(org))
        heartbeats(instances.schema_version(), PERSON_IDENTITY_MIGRATION)
        assert await person_identity.identities_open() is True
    assert [p.person_keys for p in chat.participants] == [()] * len(FIXTURE["chat_members"])
    assert chat.participants[0].email_verified and chat_keys == []
