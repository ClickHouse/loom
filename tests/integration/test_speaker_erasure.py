"""A speaker erasure on the real schema: a namespace holding two Zoom transcripts in which
one person speaks, one of them titled with their name, and a third the person attended
without a word. The request built from the preview erases the person's turns from the
current text and from every earlier row of each document, removes their participant
entry, gives the title that names them a neutral one, keeps everyone else's turns, and a
meeting written after it stores none of the person's turns. The ledger and the list name
the person by counts and hashes only.

A defect these fail on: a rewrite that drops another speaker's turn, a purge that leaves
a row below the rewritten head, a silent attendee left listed, a title left naming the
person, a later write the suppression entry does not reach, and a clear email in the
ledger or the list.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
from loom.erasure import speaker_request_from_preview

from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.speaker_text import PLACEHOLDER
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
STAGING = "I can start with the staging cluster next sprint."
LATER = "The rollout notes go out with the release on Tuesday."
_ROWS = (
    "SELECT title, content FROM loom.documents"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_PARTICIPANTS = (
    "SELECT participants FROM loom.discussion_turns"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_SUPPRESSED = (
    "SELECT count() FROM loom.audit_log"
    " WHERE org = {org:String} AND event_type = 'speaker.suppressed'"
)


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _rows(ch: Any, org: str, ns: str, uri: str) -> list[tuple[str, str]]:
    return list(ch.query(_ROWS, parameters={"org": org, "ns": ns, "uri": uri}).result_rows)


def test_a_speaker_erasure_removes_the_persons_turns_and_keeps_them_out_later(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-erasure"), f"eng-{uuid.uuid4().hex[:8]}"
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> tuple[str, str, str]:
        await sources_store.insert_source(weekly)
        planning = await _speakers.meeting(
            weekly,
            "Weekly planning 2026-11-03",
            [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)],
            [ANA, BEN],
        )
        interview = await _speakers.meeting(
            weekly, "Interview: Ana Ruiz", [("Ben Ortiz", DEMO), ("Ana Ruiz", STAGING)], [ANA, BEN]
        )
        standup = await _speakers.meeting(
            weekly, "Standup 2026-11-04", [("Ben Ortiz", DEMO)], [ANA, BEN]
        )
        return planning, interview, standup

    planning, interview, standup = run(seed)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    answer = _post(control_plane_url, admin, "erasure.speaker_preview", request)
    [found] = answer["namespaces"]
    assert {d["source_uri"]: d["participant_only"] for d in found["documents"]} == {
        planning: False,
        interview: False,
        standup: True,
    }
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-1"
    )
    started = _post(control_plane_url, admin, "erasure.request", {"org": org, **body})
    erasure_id = started["erasure_id"]

    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(
            _post(
                control_plane_url, admin, "erasure.status", {"org": org, "erasure_id": erasure_id}
            )
        )
        return status.get("status") in ("completed", "failed", "abandoned")

    # The census waits for writes that read the entries before the suppression step.
    wait_until(done, max_wait=420, interval=2, description="the speaker saga's end")
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert status["reference"] == "T-1"
    assert (status["documents_rewritten"], status["turns_removed"]) == (3, 2)
    assert status["titles_rewritten"] == 1
    assert EMAIL not in json.dumps(status)

    # No row below the rewritten head is left, and the head keeps Ben's turn.
    for uri in (planning, interview):
        rows = _rows(ch_client, org, ns, uri)
        assert rows, uri
        for title, content in rows:
            assert SHIP not in content and STAGING not in content, content
            assert PLACEHOLDER in content and DEMO in content, content
            assert "Ana Ruiz" not in title, title
    # The silent attendee's participant entry is gone from every turn map of the meeting.
    params = {"org": org, "ns": ns, "uri": standup}
    maps = ch_client.query(_PARTICIPANTS, parameters=params).result_rows
    assert maps and all(EMAIL not in m for (m,) in maps), maps
    assert all(DEMO in content for _t, content in _rows(ch_client, org, ns, standup))
    assert {t for t, _c in _rows(ch_client, org, ns, interview)} == {
        f"Meeting · {_speakers.START:%Y-%m-%d %H:%M} UTC"
    }

    # A meeting written after the erasure stores none of the person's turns.
    later = run(
        lambda: _speakers.meeting(
            weekly,
            "Weekly planning 2026-11-10",
            [("Ana Ruiz", LATER), ("Ben Ortiz", DEMO)],
            [ANA, BEN],
        )
    )
    [(_title, content)] = _rows(ch_client, org, ns, later)
    assert LATER not in content and DEMO in content and PLACEHOLDER in content
    wait_until(
        lambda: ch_client.query(_SUPPRESSED, parameters={"org": org}).result_rows[0][0] >= 1,
        description="the suppression's audit row",
    )

    # The list finds the saga by the person's email, and names no one.
    listed = _post(control_plane_url, admin, "erasure.list", {"org": org, "person_email": EMAIL})
    rows = listed["rows"]
    assert [r["erasure_id"] for r in rows] == [erasure_id]
    assert rows[0]["reference"] == "T-1"
    assert EMAIL not in json.dumps(rows)
