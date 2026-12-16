"""decision.review_queue on the real schema: the meeting and Slack decisions of a namespace
that wait for a person, newest meeting first, counted, paged, filtered by participant,
evidence request, item, key and window; and with `marked_wrong` the decisions whose mark
stands, newest mark first.

A defect these fail on: a confirmed decision still listed, a decision listed twice or
skipped across pages, a count that differs from what the pages hold, a decision older
than the window listed without `window_days: 0` or not counted in `older_total`, a
participant's item not counted as theirs, a decision pending a privacy purge offered for
review, a withdrawn mark still listed, or another meeting's text in a row.

The meetings are written and mined in-process; the queue reads and the reviews go to the
server. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.core.datetimes import utc_now
from server.knowledge.domain.discussion import Participant
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ANA = "ana@acme.com"
CY = "cy@acme.com"
QUEUE = "decision.review_queue"


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("review-queue")


class _People:
    """Calls over HTTP as a person with `role` on the namespace."""

    def __init__(self, url: str, org: str, ns: str, mint: Callable[..., str]) -> None:
        self.url, self.org, self.ns, self.mint = url, org, ns, mint

    async def post(self, who: str, op: str, *, role: str = "viewer", **body: Any) -> httpx.Response:
        token = self.mint(
            org=self.org,
            namespaces=[self.ns],
            roles=[role],
            subject=who,
            is_service_account=False,
        )
        async with httpx.AsyncClient(
            base_url=self.url, headers={"Authorization": f"Bearer {token}"}, timeout=120
        ) as client:
            return await client.post(
                f"/v1/{op}", json={"org": self.org, "namespace": self.ns, **body}
            )

    async def call(self, who: str, op: str, **body: Any) -> dict[str, Any]:
        r = await self.post(who, op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        out: dict[str, Any] = r.json()
        return out


async def _meeting(
    org: str,
    ns: str,
    title: str,
    days_ago: float,
    *participants: Participant,
    mined: bool = False,
    uploader: str = "",
) -> tuple[str, str, str]:
    """A meeting held `days_ago` and its decision: its uri, the decision's key and memory
    id. `mined`: by the extractor, which mines the same key from every meeting of a
    namespace (the fake model names its scenario by the section); else recorded with its
    edge as a mining pass writes them, a scenario of its own per meeting, the edge naming
    `uploader` as the document's."""
    start = utc_now().replace(microsecond=0) - timedelta(days=days_ago)
    uri = await lineage.add_meeting(org, ns, participants, start=start, title=title)
    if mined:
        (key,) = await lineage.mine(org, ns, uri)
    else:
        key = await _recorded_from(org, ns, uri, title, uploader)
    return uri, key, str((await lineage.rows(org, ns))[key]["memory_id"])


async def _recorded_from(org: str, ns: str, uri: str, title: str, uploader: str) -> str:
    """The extractor's decision on the meeting `uri` with its live edge, the outcome quote
    located in Ben's turn; its key."""
    from server.knowledge.domain.sources import json_object
    from server.knowledge.store import documents

    (doc,) = await documents.get_many_by_uris(org, ns, [uri])
    section = "(untitled)"
    key = await lineage.record_as_extractor(
        org,
        ns,
        f"knowledge:{ns}/{uri}#{section}",
        f"export ship date in {title}",
        lineage.MEETING_OUTCOME,
    )
    at = doc.content.index(lineage.MEETING_OUTCOME)
    quote = replace(
        lineage.MEETING_QUOTE, char_start=at, char_end=at + len(lineage.MEETING_OUTCOME)
    )
    stored = doc.metadata if isinstance(doc.metadata, dict) else json_object(doc.metadata or "")
    metadata = {**stored, "_tags": doc.tags or [], "_user_id": uploader}
    await lineage.record_mined(org, ns, key, ns, uri, section, quote, metadata)
    return key


async def _mark_wrong(org: str, ns: str, memory_id: str, actor: str) -> str:
    """Mark the decision wrong as a reviewer's reject does: its head `rejected`, and a
    reject record; the record's id."""
    from server.memory.store import decision_reviews, lifecycle
    from server.memory.store.reads import heads_by_ids

    head = (await heads_by_ids(org, ns, [memory_id]))[memory_id]
    review_id = uuid.uuid4().hex
    row = decision_reviews.record_row(
        org,
        head.model_dump(),
        memory_id,
        at=utc_now(),
        review_id=review_id,
        action="reject",
        via="decision.review",
        actor=actor,
        sha_before=str(head.content_sha256 or ""),
        sha_after=str(head.content_sha256 or ""),
        reason="never decided",
    )
    await decision_reviews.insert_records([row])
    await lifecycle.reject_by_identity(
        org, ns, head.agent, head.user_id, head.memory_key, "marked wrong"
    )
    return review_id


async def _withdraw_mark(org: str, ns: str, memory_id: str, actor: str, review_id: str) -> None:
    from server.memory.store import decision_reviews
    from server.memory.store.reads import heads_by_ids

    head = (await heads_by_ids(org, ns, [memory_id]))[memory_id]
    row = decision_reviews.record_row(
        org,
        head.model_dump(),
        memory_id,
        at=utc_now(),
        review_id=uuid.uuid4().hex,
        action="withdraw",
        via="decision.review",
        actor=actor,
        sha_before="",
        sha_after="",
        withdraws=review_id,
    )
    await decision_reviews.insert_records([row])


async def test_waiting_decisions_list_newest_first_with_counts_pages_and_actions(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when the rows are not newest meeting first, when the counts or the
    participant count are off, when `participant_mine` keeps another item, when paging
    one row a page skips or repeats one, when a participant is not offered confirm, or
    when a confirmed decision is still listed."""
    ns = "planning"
    ana = Participant("Ana Ruiz", ANA, "zoom-user-1")
    _, older_key, older_id = await _meeting(org, ns, "Weekly planning", 3, ana)
    newer_uri, newer_key, newer_id = await _meeting(org, ns, "Design sync", 1, mined=True)
    people = _People(control_plane_url, org, ns, mint_test_token)

    page = await people.call(ANA, QUEUE)
    assert [r["memory_key"] for r in page["rows"]] == [newer_key, older_key], page
    assert (page["total"], page["participant_items"], page["older_total"]) == (2, 1, 0)
    assert page["next_cursor"] == ""
    newer, older = page["rows"]
    assert (newer["origin"], newer["item"]["source_uri"]) == ("meeting", newer_uri)
    assert newer["item"]["title"] == "Design sync" and newer["item"]["link"]
    assert newer["confirmation"]["state"] == "unconfirmed"
    assert newer["quote"]["speaker"] == "Ben" and newer["quote"]["turn_before"] == ""
    assert newer["quote"]["turn_after"] == "Ana Ruiz: The customer demo is on Monday."
    assert newer["review_refusals"] == {"confirm": "no_participant_emails"}
    assert (older["review_actions"], older["caller_participant"]) == (["confirm"], True)
    assert ANA not in str(page)  # the attendee list decides, and is never served

    mine = await people.call(ANA, QUEUE, participant_mine=True)
    assert [r["memory_id"] for r in mine["rows"]] == [older_id], mine
    assert (mine["total"], mine["participant_items"]) == (1, 1)

    first = await people.call(ANA, QUEUE, limit=1)
    assert [r["memory_id"] for r in first["rows"]] == [newer_id] and first["next_cursor"]
    second = await people.call(ANA, QUEUE, limit=1, cursor=first["next_cursor"])
    assert [r["memory_id"] for r in second["rows"]] == [older_id], second
    assert second["next_cursor"] == ""
    changed = await people.post(ANA, QUEUE, limit=1, cursor=first["next_cursor"], origin="chat")
    assert changed.status_code == 422, changed.text
    assert changed.json()["detail"]["code"] == "CURSOR_FILTERS_CHANGED"

    await people.call(
        ANA,
        "decision.review",
        memory_id=older_id,
        action="confirm",
        if_match_sha256=older["content_sha256"],
    )
    after = await people.call(ANA, QUEUE)
    assert [r["memory_id"] for r in after["rows"]] == [newer_id], after


async def test_the_window_hides_older_meetings_and_counts_them(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a meeting older than the window is listed by default, when the empty
    page does not count it in `older_total`, or when `window_days: 0`, its key or its
    meeting's uri does not list it."""
    ns = "retro"
    uri, key, memory_id = await _meeting(org, ns, "Quarterly retro", 90)
    people = _People(control_plane_url, org, ns, mint_test_token)

    page = await people.call(CY, QUEUE)
    assert (page["rows"], page["total"], page["older_total"]) == ([], 0, 1), page
    every = await people.call(CY, QUEUE, window_days=0)
    assert [r["memory_id"] for r in every["rows"]] == [memory_id], every
    assert every["older_total"] == 0
    one = await people.call(CY, QUEUE, memory_key=key, window_days=0)
    assert [r["memory_id"] for r in one["rows"]] == [memory_id], one
    by_item = await people.call(CY, QUEUE, source_uri=uri, window_days=0)
    assert [r["memory_id"] for r in by_item["rows"]] == [memory_id], by_item
    other_item = await people.call(CY, QUEUE, source_uri=f"{uri}-other", window_days=0)
    assert other_item["rows"] == [] and other_item["total"] == 0


async def test_a_decision_pending_its_privacy_purge_is_not_offered(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision whose live edge the user scrub stamped `erasure` (its purge
    pending) is still listed or counted."""
    from server.erasure.store import steps_lineage

    ns = "privacy"
    uri, _key, kept_id = await _meeting(org, ns, "Hiring sync", 2)
    await _meeting(org, ns, "Vendor call", 1, uploader="u-erased")
    assert await steps_lineage.scrub_user_edges(org, "u-erased") == 1
    people = _People(control_plane_url, org, ns, mint_test_token)

    page = await people.call(CY, QUEUE)
    assert [r["memory_id"] for r in page["rows"]] == [kept_id], page
    assert page["total"] == 1 and uri == page["rows"][0]["item"]["source_uri"]


async def test_marked_wrong_lists_standing_marks_newest_first(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a marked decision is in the waiting list, when the marked_wrong view
    is not newest mark first or misses who marked it, when a withdrawn mark is still
    listed, or when a waiting-only filter is accepted with it."""
    ns = "marks"
    _, _, first_id = await _meeting(org, ns, "Pricing review", 2)
    _, _, second_id = await _meeting(org, ns, "Launch review", 1)
    first_mark = await _mark_wrong(org, ns, first_id, f"human:{CY}")
    await _mark_wrong(org, ns, second_id, f"human:{CY}")
    people = _People(control_plane_url, org, ns, mint_test_token)

    waiting = await people.call(ANA, QUEUE)
    assert waiting["rows"] == [], waiting
    marked = await people.call(ANA, QUEUE, marked_wrong=True)
    assert [r["memory_id"] for r in marked["rows"]] == [second_id, first_id], marked
    mark = marked["rows"][0]["confirmation"]["marked_wrong"]
    assert mark["actor"] == f"human:{CY}" and marked["rows"][0]["origin"] == "meeting"
    assert "never decided" not in str(marked)  # a reject's reason is served by show only
    meetings = await people.call(ANA, QUEUE, marked_wrong=True, origin="chat")
    assert meetings["rows"] == []

    await _withdraw_mark(org, ns, first_id, f"human:{CY}", first_mark)
    after = await people.call(ANA, QUEUE, marked_wrong=True)
    assert [r["memory_id"] for r in after["rows"]] == [second_id], after

    refused = await people.post(ANA, QUEUE, marked_wrong=True, participant_mine=True)
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "filters"), detail
