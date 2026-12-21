"""A person erasure confirmed against what its documents hold since the preview, on the
real schema: meetings of one recording source, each synced again between the preview and
the confirmation.

When the person's words in one meeting change at the same place in the recording, the
confirmation built from that preview refuses 409 `preview_stale` naming that meeting
alone: another speaker's edit of their own words and a third speaker's reply in a second
meeting refuse nothing. The confirmation built from a new preview is accepted, and the
erasure leaves none of the person's words, old or new, in any row of either meeting while
the other speakers' stay.

When the person's line is gone from a meeting's next sync while the revision below still
holds it, the confirmation refuses nothing: the erasure counts the meeting in
`copies_purged`, purges every revision below its head, and the next sync of the meeting
with the person's line stores none of it. The receipt carries the fixed sentences for
what the erasure leaves inside another author's unit and for what a namespace admin's
erasure covered.

A defect these fail on: a stale check that misses an edit in place or refuses on another
author's edit or reply; a confirmation that refuses a passage its source removed, or an
erasure that leaves the revision below the head holding it; a keep-out entry the next
sync passes; a receipt without its sentences or with another view's.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
from loom.erasure import speaker_request_from_preview

from server.erasure.domain.scope_sentences import SCOPE_SENTENCES, UNATTRIBUTED_CLAUSE
from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
SHIP = "We ship the export on Friday after the review."
SHIP_EDITED = "We ship the export on Thursday before the review starts."
STAGING = "I can start with the staging cluster next sprint."
DEMO = "Then the demo moves to Monday morning."
DEMO_EDITED = "Then the demo moves to Tuesday afternoon instead."
REPLY = "Works for me, I will book the room."
_ROWS = (
    "SELECT content FROM loom.documents"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_HEAD = (
    "SELECT content FROM loom.documents FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _finished(url: str, token: str, org: str, erasure_id: str) -> dict[str, Any]:
    """The saga's status once it ended."""
    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(_post(url, token, "erasure.status", {"org": org, "erasure_id": erasure_id}))
        return status.get("status") in ("completed", "failed", "abandoned")

    # The census waits for writes that read the entries before the suppression step.
    wait_until(done, max_wait=420, interval=2, description="the speaker saga's end")
    return status


def _request(url: str, token: str, org: str, ns: str) -> dict[str, Any]:
    """The erasure.request body built from a new preview of Ana in `ns`."""
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    answer = _post(url, token, "erasure.speaker_preview", request)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-7"
    )
    return {"org": org, **body}


class _Meetings:
    """Meetings of one recording source of `ns`, each synced again by its id."""

    def __init__(self, ch: Any, org: str, ns: str) -> None:
        self.ch, self.org, self.ns = ch, org, ns
        self.src = _speakers.source(org, ns, "Weekly planning", "recording")
        run(lambda: sources_store.insert_source(self.src))

    def sync(
        self,
        meeting_id: str,
        lines: list[tuple[str, str]],
        participants: list[Participant],
        hours: int,
    ) -> str:
        """The meeting `meeting_id` written as its sync writes it, changed `hours` after
        the first; its address."""
        return run(
            lambda: _speakers.meeting(
                self.src,
                f"Planning {meeting_id}",
                lines,
                participants,
                meeting_id=meeting_id,
                modified=_speakers.START + timedelta(hours=hours),
            )
        )

    def rows(self, uri: str) -> list[str]:
        params = {"org": self.org, "ns": self.ns, "uri": uri}
        return [str(c) for (c,) in self.ch.query(_ROWS, parameters=params).result_rows]

    def head(self, uri: str) -> str:
        params = {"org": self.org, "ns": self.ns, "uri": uri}
        return str(self.ch.query(_HEAD, parameters=params).result_rows[0][0])


def test_an_edit_of_the_persons_words_refuses_until_a_new_preview_and_another_authors_does_not(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-stale"), f"eng-{uuid.uuid4().hex[:8]}"
    meetings = _Meetings(ch_client, org, ns)
    first, second = uuid.uuid4().hex[:10], uuid.uuid4().hex[:10]
    edited = meetings.sync(first, [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN], 0)
    other = meetings.sync(second, [("Ana Ruiz", STAGING), ("Ben Ortiz", DEMO)], [ANA, BEN], 0)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    sent = _request(control_plane_url, admin, org, ns)

    # Ana's words change in place; Ben edits his own words and Cy answers.
    meetings.sync(first, [("Ana Ruiz", SHIP_EDITED), ("Ben Ortiz", DEMO)], [ANA, BEN], 1)
    meetings.sync(
        second,
        [("Ana Ruiz", STAGING), ("Ben Ortiz", DEMO_EDITED), ("Cy Park", REPLY)],
        [ANA, BEN],
        1,
    )
    stale = _call(control_plane_url, admin, "erasure.request", sent)
    assert stale.status_code == 409, stale.text[:500]
    detail = stale.json()["detail"]
    assert detail["reason"] == "preview_stale"
    assert detail["documents"] == [{"namespace": ns, "source_uri": edited}], detail

    started = _post(
        control_plane_url, admin, "erasure.request", _request(control_plane_url, admin, org, ns)
    )
    status = _finished(control_plane_url, admin, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert status["documents_rewritten"] == 2, status
    for content in meetings.rows(edited):
        assert SHIP not in content and SHIP_EDITED not in content, content
        assert DEMO in content, content
    for content in meetings.rows(other):
        assert STAGING not in content, content
        assert DEMO_EDITED in content and REPLY in content, content


def test_a_passage_gone_from_the_head_since_the_preview_is_purged_from_every_revision(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-gone"), f"eng-{uuid.uuid4().hex[:8]}"
    meetings = _Meetings(ch_client, org, ns)
    first, second = uuid.uuid4().hex[:10], uuid.uuid4().hex[:10]
    gone = meetings.sync(first, [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN], 0)
    meetings.sync(second, [("Ana Ruiz", STAGING), ("Ben Ortiz", DEMO)], [ANA, BEN], 0)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    sent = _request(control_plane_url, admin, org, ns)

    # The next sync of the first meeting holds Ben's line alone; the revision below keeps
    # Ana's.
    meetings.sync(first, [("Ben Ortiz", DEMO)], [BEN], 1)
    assert any(SHIP in content for content in meetings.rows(gone))

    started = _post(control_plane_url, admin, "erasure.request", sent)
    status = _finished(control_plane_url, admin, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert (status["copies_purged"], status["already_removed"]) == (1, 0), status
    rows = meetings.rows(gone)
    assert rows and all(SHIP not in content and DEMO in content for content in rows), rows
    assert status["unattributed"] == UNATTRIBUTED_CLAUSE
    assert status["scope_sentence"] == SCOPE_SENTENCES["namespace_admin"]

    # The next sync with Ana's line stores none of it.
    meetings.sync(first, [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN], 2)
    head = meetings.head(gone)
    assert SHIP not in head and DEMO in head, head
