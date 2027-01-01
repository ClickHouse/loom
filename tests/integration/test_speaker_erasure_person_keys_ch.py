"""A chat member and a tracker author found by the person keys their participants hold,
erased on the real schema, in this process: a Slack thread whose member stores no email,
and a tracker issue whose author stores none, each participant given the person keys of
the person's email by its source's identity stream, are listed by a preview for that
email, the member id and the user id matched by step `email`. A request built from the answer that
names the email alone is confirmed with both ids' hashes taken from the preview record; the keep-out
entry holds them, the rewrite removes each one's turns and participant with its keys, the residue
counts nothing, and the thread and the issue synced again store none of their turns. S10 reads the
row's keys through their index.

A defect these fail on: S10 bound by anything but the email's person keys, matching
another participant of the map or reading chat member ids alone, a found id left out of
the record or of the stored scope, a keep-out entry or a rewrite that does not match the
participant by its id, keys left on a rewritten map, and an S10 row condition the index
cannot serve.

Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from typing import Any

import pytest
from loom.erasure import speaker_request_from_preview

from server.core import keyed_hash
from server.core.datetimes import naive_utc_now
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput
from server.erasure.app import speaker_saga
from server.erasure.app.speaker_preview import speaker_preview
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.scopes import parse_speaker_scope
from server.knowledge.app import native_write
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.kinds.base import NativeDocument
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources as sources_store
from server.knowledge.store import speaker_matches
from server.memory.app import person_identity
from server.memory.domain.person_identity import email_keys
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _in_process, _speakers
from tests.integration._resources import unique_org
from tests.integration.test_speaker_erasure_native import _UIDS, _issue_on_tracker

pytestmark = pytest.mark.asyncio

EMAIL = "ana.lima@example.com"
ANA, BEN = "U0ANA1", "U0BEN2"
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
LATER = "The rollout notes go out with the release on Tuesday."
THANKS = "Noted, thanks."
WHERE = "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
# The tracker issue's lines, by account: the author's, then a comment of another user's.
FILED = "Uploads should retry with backoff before failing."
AGREED = "Backoff caps at one minute between tries."
REFILED = "The retry budget should be configurable."
AUTHOR = _UIDS["ana"]


@pytest.fixture
def entity_hash_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test entity hash key, so the case draws none of the deployment's."""
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


@pytest.fixture
def linked(monkeypatch: pytest.MonkeyPatch) -> dict[str, tuple[str, ...]]:
    """Upstream id -> the person keys of the record it names in a source's identity stream:
    what a write stamps on the participant of that id."""
    keys: dict[str, tuple[str, ...]] = {}

    async def linked_keys(_org: str, _scope: Any, ids: Any) -> dict[str, tuple[str, ...]]:
        return {i: keys[i] for i in ids if i in keys}

    monkeypatch.setattr(person_identity, "linked_keys", linked_keys)
    return keys


async def _issue(src: KnowledgeSource, minute: int, again: str = "") -> str:
    """The tracker issue its author opened and another user answered, written as the
    tracker's sync writes it; with `again`, the author's next comment too. Its address."""
    lines = [("ana", FILED), ("ben", AGREED), *([("ana", again)] if again else [])]
    doc: NativeDocument = _issue_on_tracker(minute, lines)
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await native_write.write_native(src, doc) == "written"
    return doc.source_uri


def _rows(ch_client: Any, sql: str, org: str, ns: str, uri: str) -> list[tuple[Any, ...]]:
    params = {"org": org, "ns": ns, "uri": uri}
    return [tuple(r) for r in ch_client.query(f"{sql} {WHERE}", parameters=params).result_rows]


@pytest.mark.usefixtures("entity_hash_key")
async def test_participants_found_by_their_stored_identity_are_erased_and_kept_out(
    ch_client: Any, linked: dict[str, tuple[str, ...]]
) -> None:
    org, ns = unique_org("person-keys"), f"chat-{uuid.uuid4().hex[:8]}"
    chat = dataclasses.replace(_speakers.source(org, ns, "Launch", "slack"), identity_stream=True)
    tracker = dataclasses.replace(
        _speakers.source(org, ns, "Tracker", "linear"),
        items=[{"type": "workspace", "include": ["issues"]}],
        identity_stream=True,
    )
    keys = email_keys(org, [EMAIL])
    linked.update({ANA: keys, AUTHOR: keys})
    ana = Participant("Ana Lima", "", ANA, store_kind="slack")
    ben = Participant("Ben Ode", "ben@example.com", BEN, store_kind="slack")
    request: dict[str, Any] = {"namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    async with _in_process.stores():
        for src in (chat, tracker):
            await sources_store.insert_source(src)
        uri = await _speakers.thread(
            chat, "#launch", [("Ana Lima", SHIP), ("Ben Ode", DEMO)], [ana, ben]
        )
        issue = await _issue(tracker, 5)
        answer = await speaker_preview(ErasureSpeakerPreviewInput(org=org, **request), caller=None)
        [block] = answer.namespaces
        assert sorted(d.source_uri for d in block.documents) == sorted([uri, issue])
        found = sorted((m.kind, m.id, m.step) for m in block.matched_ids)
        assert found == [("linear", AUTHOR, "email"), ("slack", ANA, "email")]

        # Built from the answer, then naming the email alone: the record keys the scope.
        body = speaker_request_from_preview(
            {"request": request, "answer": answer.model_dump(mode="json")},
            requester="ops@example.com",
            reference="T-1",
        )
        scope = json.loads(body["scope_value"])
        assert scope["identifiers"]["slack_user_ids"] == [ANA]
        assert scope["identifiers"]["upstream_ids"] == [f"linear:{AUTHOR}"]
        scope["identifiers"]["slack_user_ids"] = []
        del scope["identifiers"]["upstream_ids"]
        body["scope_value"] = json.dumps(scope)
        prepared = await speaker_saga.prepare(
            ErasureRequestInput(org=org, **body), decisions_reach="scope"
        )
        stored = parse_speaker_scope(prepared.scope_value)
        assert stored.slack_user_ids == (person_hash(org, "slack_id", ANA),)
        assert stored.upstream_ids == (person_hash(org, "uid", f"linear:{AUTHOR}"),)
        assert ANA not in prepared.scope_value and AUTHOR not in prepared.scope_value

        row = {"requested_at": naive_utc_now(), "actor": "human:ops", "reference": "T-1"}
        erasure_id = str(uuid.uuid4())
        run = await speaker_saga.start_run(org, erasure_id, prepared.scope_value, row)
        await speaker_saga.step_suppress(run)
        assert await speaker_saga.step_rewrite(run) == 2
        await speaker_saga.step_purge_versions(run)
        residue = await speaker_saga.speaker_residue(run)
        # ReplacingMergeTree can merge away a revision as soon as the next one lands.
        read = "SELECT version, content FROM loom.documents"
        rewritten = {key: _rows(ch_client, read, org, ns, key) for key in (uri, issue)}
        changed = [("Ana Lima", LATER), ("Ben Ode", DEMO), ("Ben Ode", THANKS)]
        assert await _speakers.thread(chat, "#launch", changed, [ana, ben], link=uri) == uri
        assert await _issue(tracker, 9, again=REFILED) == issue
    assert not any(residue.values()), residue

    entries = ch_client.query(
        "SELECT slack_id_sha256, uid_sha256 FROM loom.speaker_suppressions FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND erasure_id = {id:UUID}",
        parameters={"org": org, "ns": ns, "id": erasure_id},
    ).result_rows
    assert entries == [
        ([person_hash(org, "slack_id", ANA)], [person_hash(org, "uid", f"linear:{AUTHOR}")])
    ]

    # Every stored revision, the re-synced ones included, keeps the other author's words
    # and holds no word, participant or key of Ana's.
    for address, gone, kept, again in ((uri, SHIP, DEMO, LATER), (issue, FILED, AGREED, REFILED)):
        before = rewritten[address]
        after = _rows(ch_client, read, org, ns, address)
        assert before and after
        assert max(v for v, _ in after) > max(v for v, _ in before)
        for _, content in before + after:
            assert gone not in content and again not in content and kept in content, content
        maps = _rows(
            ch_client,
            "SELECT participants, person_keys FROM loom.discussion_turns",
            org,
            ns,
            address,
        )
        assert maps
        for participants, person_keys in maps:
            assert ANA not in participants and AUTHOR not in participants, participants
            assert person_keys == [], person_keys

    # S10 picks the latest revisions holding a key through their index, the participants
    # unread. EXPLAIN shows no plan of an IN subquery's set, so the subquery is explained.
    sql = speaker_matches.IDENTIFIED_IDS
    start = sql.index("SELECT namespace, source_uri, max(revision)")
    end = sql.index("GROUP BY namespace, source_uri", start)
    params = {"org": org, "nss": [ns], "keys": list(keys)}
    plan = ch_client.query(
        f"EXPLAIN indexes = 1 {sql[start:end]}GROUP BY namespace, source_uri", parameters=params
    ).result_rows
    assert "idx_person_keys" in "\n".join(str(r[0]) for r in plan), plan
