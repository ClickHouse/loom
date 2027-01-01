"""Rows a person erasure's requester adds from the identifier search, on the real schema.

The person speaks in a meeting of namespace E, the one the preview searches. Namespace O,
which it does not search, holds an uploaded page and a memory whose text names them. The
org admin runs the identifier search's calls in O, previews E and adds the rows the
search found from its answers, the memory by its id alone: each is read again from its
current text and labelled to be erased whole, with the line that names the person. A
namespace admin of E who lists the same preview sees neither row, and confirming the
org admin's preview is refused without O named. The org admin's confirmation erases
both: the search finds neither again, the receipt lists each row erased and names O as
reached for them, and the census ends at zero.

A page whose matched line is edited after the preview refuses the confirmation 409
`preview_stale`, naming that row; previewed again, the erasure leaves the row its
request leaves out, and Preview again from the completed erasure carries that row and
its leave-out while the erased row is answered missing. One synced document past what an
answer lists, and one memory past what a page of keys holds: the rows are added over
four pages, and the preview lists each of them once across its answers. Previewed again
with every document and five of the memories, they are listed across two answers, the
request names none of them, and one confirmation erases every one, the receipt counting
them all; the memories not added stay. A synced document under a legal hold is listed
held, waits with the census leaving it out, and goes at the hold's release, counted
erased only then.

A defect these fail on: an added row erased from a stale text or labelled from the
file's line, a row listed to a caller who does not read its namespace, a namespace
admin's confirmation that writes past its namespace, an added row left in place or
counted as left by the census, a receipt that does not name what it erased, a
confirmation that erases a row whose line changed since the preview, a leave-out lost
by Preview again, a listing, request or erasure that stops at one page, and a held
document erased before its release, counted before it, or left after it.

CI runs the file under either memory authority (the ClickHouse parts and
`integration-postgres`). The release leg runs in this process (`hold_waits.run_released`),
on the test's namespace only. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from collections.abc import Callable
from secrets import token_hex
from typing import Any

import httpx
import pytest
from loom.erasure import parse_added_text, speaker_request_from_preview

from server.core.background import bounded_gather
from server.erasure.app import hold_waits, speaker_added
from server.erasure.domain.added_rows import ADDED_LISTED, ADDED_PAGE_KEYS
from server.erasure.store import speaker_items
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import speaker_documents, writes
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
PAGE = f"budget review\nowner: {EMAIL}\nreply: thanks, noted"
SYNCED = "team-drive"


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _finished(
    url: str, token: str, org: str, erasure_id: str, max_wait: float = 420
) -> dict[str, Any]:
    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(_post(url, token, "erasure.status", {"org": org, "erasure_id": erasure_id}))
        return status.get("status") in ("completed", "failed", "abandoned")

    wait_until(done, max_wait=max_wait, interval=2, description="the speaker saga's end")
    return status


def _search(url: str, token: str, org: str, ns: str) -> str:
    """The identifier search's answers in `ns` for the person's email, as its script
    appends them to its file: each grep page until `next_cursor` is null, then each
    memory.list page from `offset + rows_read` until `truncated` is false."""
    grep = {"org": org, "namespace": ns, "pattern": EMAIL, "ignore_case": True, "limit": 1000}
    answers: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        answers.append(_post(url, token, "knowledge.grep", {**grep, "cursor": cursor}))
        cursor = answers[-1].get("next_cursor")
        if not cursor:
            break
    every = {"agent": "*", "user_id": "*", "session_id": "*"}
    memories = {"org": org, "namespace": ns, **every, "contains": EMAIL}
    offset = 0
    while True:
        answers.append(_post(url, token, "memory.list", {**memories, "offset": offset}))
        offset += answers[-1]["rows_read"]
        if not answers[-1]["truncated"]:
            break
    return "".join(f"{json.dumps(a)}\n" for a in answers)


def _meeting(org: str, ns: str) -> None:
    """A meeting of `ns` where the person speaks: what the preview searches."""
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> None:
        await sources_store.insert_source(weekly)
        await _speakers.meeting(
            weekly,
            "Weekly planning 2026-11-03",
            [("Ana Ruiz", "We ship the export on Friday."), ("Ben Ortiz", "Then the demo.")],
            [ANA, BEN],
        )

    run(seed)


def _namespaces() -> tuple[str, str]:
    return f"eng-{uuid.uuid4().hex[:8]}", f"ops-{uuid.uuid4().hex[:8]}"


def _synced(org: str, ns: str, uris: list[str]) -> None:
    """Documents of `ns` at `uris`, each naming the person, as the source SYNCED writes
    them."""

    async def write(uri: str) -> None:
        body = KnowledgeUpsertInput(
            org=org,
            namespace=ns,
            source_uri=uri,
            title=uri,
            content=PAGE,
            tags=[f"source:{SYNCED}"],
            source_class="imported",
        )
        with pipeline_actor(SYNC_WORKER_ACTOR):
            assert (await writes.handle_knowledge_upsert(body, duplicate_hints=False)).written

    async def seed() -> None:
        await bounded_gather(8, (write(u) for u in uris))

    run(seed)


def _live(url: str, token: str, org: str, ns: str, uri: str) -> bool:
    got = _post(url, token, "knowledge.get", {"org": org, "namespace": ns, "source_uri": uri})
    return bool(got.get("found")) and not got.get("superseded")


def test_rows_added_from_the_search_are_erased_only_by_a_caller_who_reaches_them(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    url = control_plane_url
    org = unique_org("speaker-added")
    e, o = _namespaces()
    _meeting(org, e)
    org_admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    scope = {"org": org, "namespace": o, "agent": "w"}
    uri = f"doc://notes/budget-{uuid.uuid4().hex[:6]}"
    _post(url, org_admin, "knowledge.add", {**scope, "content": PAGE, "source_uri": uri})
    fact = f"Ask {EMAIL} about the budget review"
    written = _post(url, org_admin, "memory.set", {**scope, "memory_key": "owner", "value": fact})
    memory_id = written["memory_id"]

    request = {"org": org, "namespaces": [e], "identifiers": {"emails": [EMAIL]}}
    pages = parse_added_text(_search(url, org_admin, org, o))
    assert pages == [{"namespace": o, "documents": [uri]}, {"memories": [memory_id]}]
    answer = _post(url, org_admin, "erasure.speaker_preview", {**request, "added_rows": pages})
    assert answer["added_unrecorded"] == []
    rows = {r["key"]: r for r in answer["added_rows"]}
    assert {k: (r["kind"], r["label"], r["not_searched"]) for k, r in rows.items()} == {
        uri: ("document", "erased_whole", True),
        memory_id: ("memory", "erased_whole", True),
    }
    assert [(x["line"], x["text"], x["kind"]) for x in rows[uri]["lines"]] == [
        (2, f"owner: {EMAIL}", "identifier")
    ]
    # A memory's lines are those of its value as stored, a JSON string.
    assert [x["text"] for x in rows[memory_id]["lines"]] == [json.dumps(fact)]

    # E's admin reads none of O's rows, and may not erase them.
    e_admin = mint_test_token(org=org, namespaces=[e], roles=["admin"], subject="ada")
    listed = _post(
        url, e_admin, "erasure.speaker_preview", {**request, "preview_id": answer["preview_id"]}
    )
    assert listed["continued"] is True
    assert (listed["added_rows"], listed["added_rows_total"]) == ([], 2)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-3"
    )
    refused = _call(url, e_admin, "erasure.request", {"org": org, **body})
    assert refused.status_code == 403, refused.text[:500]
    assert o not in refused.text

    started = _post(url, org_admin, "erasure.request", {"org": org, **body})
    status = _finished(url, org_admin, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert {r["key"]: r["outcome"] for r in status["added_rows"]} == {
        uri: "erased",
        memory_id: "erased",
    }
    assert status["added_erased"] == {"document": 1, "memory": 1}
    assert status["added_namespaces"] == [o]
    assert parse_added_text(_search(url, org_admin, org, o)) == []


def test_a_row_changed_since_the_preview_refuses_and_preview_again_carries_its_leave_outs(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    url = control_plane_url
    org = unique_org("speaker-added-stale")
    e, o = _namespaces()
    _meeting(org, e)
    org_admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    scope = {"org": org, "namespace": o, "agent": "w"}
    tag = uuid.uuid4().hex[:6]
    changed, kept = f"doc://notes/budget-{tag}", f"doc://notes/retro-{tag}"
    for uri in (changed, kept):
        _post(url, org_admin, "knowledge.add", {**scope, "content": PAGE, "source_uri": uri})
    request = {"org": org, "namespaces": [e], "identifiers": {"emails": [EMAIL]}}
    pages = parse_added_text(_search(url, org_admin, org, o))
    answer = _post(url, org_admin, "erasure.speaker_preview", {**request, "added_rows": pages})
    assert sorted(r["key"] for r in answer["added_rows"]) == sorted([changed, kept])
    left_out = [f"{o}/{kept}"]

    # The line that names the person changes after the preview: its confirmation erases
    # nothing and names the row.
    edited = PAGE.replace("owner:", "owner until May:")
    _post(url, org_admin, "knowledge.upsert", {**scope, "content": edited, "source_uri": changed})
    body = speaker_request_from_preview(
        {"request": request, "answer": answer},
        requester="ops@acme.test",
        reference="T-4",
        added_left_out=left_out,
    )
    stale = _call(url, org_admin, "erasure.request", {"org": org, **body})
    assert stale.status_code == 409, stale.text[:500]
    detail = stale.json()["detail"]
    assert detail["reason"] == "preview_stale"
    assert detail["added_rows"] == [{"namespace": o, "key": changed}]

    # Previewed again: the edited line is shown, and the erasure leaves the row left out.
    again = _post(url, org_admin, "erasure.speaker_preview", {**request, "added_rows": pages})
    lines = {r["key"]: [x["text"] for x in r["lines"]] for r in again["added_rows"]}
    assert lines[changed] == [f"owner until May: {EMAIL}"]
    body = speaker_request_from_preview(
        {"request": request, "answer": again},
        requester="ops@acme.test",
        reference="T-4",
        added_left_out=left_out,
    )
    started = _post(url, org_admin, "erasure.request", {"org": org, **body})
    status = _finished(url, org_admin, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert {r["key"]: r["outcome"] for r in status["added_rows"]} == {changed: "erased"}

    # Preview again from the erasure: the row it left is added again with its leave-out;
    # the one it erased is gone, so it is neither added nor named, and one call carries
    # both.
    carried = _post(
        url,
        org_admin,
        "erasure.speaker_preview",
        {**request, "from_erasure": started["erasure_id"]},
    )
    assert [(r["key"], r["label"]) for r in carried["added_rows"]] == [(kept, "erased_whole")]
    assert carried["added_left_out"] == left_out
    assert (carried["added_unrecorded"], carried["carried_next"]) == ([], None)


def _listed(
    url: str, token: str, org: str, answer: dict[str, Any], total: int
) -> list[dict[str, Any]]:
    """Every added row of a preview: the ones it answers and those of the pages after."""
    listed = list(answer["added_rows"])
    assert len(listed) == ADDED_LISTED
    following = answer["added_next"]
    while following is not None:
        rest = _post(url, token, following["op"], {"org": org, **following["arguments"]})
        # A call that only lists a later page counts the record's rows and answers no hash.
        assert (rest["added_rows_total"], rest["preview_sha256"]) == (total, "")
        listed += rest["added_rows"]
        following = rest.get("added_next")
    return listed


@pytest.mark.slow
def test_added_rows_past_one_page_are_listed_across_pages_and_erased_by_one_confirmation(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    url = control_plane_url
    org = unique_org("speaker-added-pages")
    e, o = _namespaces()
    _meeting(org, e)
    seed_source(ch_client, org, o, SYNCED)
    tag = uuid.uuid4().hex[:6]
    uris = [f"drive://budget/{tag}-{i:04d}" for i in range(ADDED_LISTED + 1)]
    _synced(org, o, uris)
    # The token outlives the wait for the erasure's end below.
    org_admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin", "admin"], ttl_seconds=2400
    )
    # Random words beside the email, so no memory reads as a duplicate of another.
    facts = [
        {"memory_key": f"budget/{i:04d}", "value": f"{token_hex(6)} {token_hex(6)} {EMAIL}"}
        for i in range(ADDED_PAGE_KEYS + 1)
    ]
    scope = {"org": org, "namespace": o, "agent": "w"}
    # In parts, each published within its own request under the Postgres authority.
    for start in range(0, len(facts), 100):
        part = facts[start : start + 100]
        _post(url, org_admin, "memory.bulk_set", {**scope, "entries": part})
    request = {"org": org, "namespaces": [e], "identifiers": {"emails": [EMAIL]}}
    pages = parse_added_text(_search(url, org_admin, org, o))
    over = len(uris) - ADDED_PAGE_KEYS
    assert [len(p.get("documents") or p["memories"]) for p in pages] == [
        ADDED_PAGE_KEYS,
        over,
        ADDED_PAGE_KEYS,
        len(facts) - ADDED_PAGE_KEYS,
    ]
    answer = _post(url, org_admin, "erasure.speaker_preview", {**request, "added_rows": pages})
    every = len(uris) + len(facts)
    assert (answer["added_unrecorded"], answer["added_rows_total"]) == ([], every)
    found = Counter((r["kind"], r["key"]) for r in _listed(url, org_admin, org, answer, every))
    assert found == Counter(
        [("document", u) for u in uris] + [("memory", m) for p in pages[2:] for m in p["memories"]]
    )
    # Each memory is purged by its own mutations, one after another, so the confirmation
    # adds every document and a few of the memories.
    few = {**pages[2], "memories": pages[2]["memories"][:5]}
    pages = [*pages[:2], few]
    total = len(uris) + len(few["memories"])
    answer = _post(url, org_admin, "erasure.speaker_preview", {**request, "added_rows": pages})
    assert (answer["added_unrecorded"], answer["added_rows_total"]) == ([], total)
    listed = _listed(url, org_admin, org, answer, total)
    documents = sorted(r["key"] for r in listed if r["kind"] == "document")
    assert (documents, len(listed)) == (uris, total)
    assert {(r["kind"], r["label"], r["synced"], r["not_searched"]) for r in listed} == {
        ("document", "erased_whole", True, True),
        ("memory", "erased_whole", False, True),
    }

    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-5"
    )
    sent = json.dumps(body)
    assert not any(r["key"] in sent for r in listed)
    started = _post(url, org_admin, "erasure.request", {"org": org, **body})
    status = _finished(url, org_admin, org, started["erasure_id"], max_wait=900)
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert status["added_erased"] == {"document": len(uris), "memory": len(few["memories"])}
    assert (len(status["added_rows"]), status["added_rows_total"]) == (ADDED_LISTED, total)
    assert {r["outcome"] for r in status["added_rows"]} == {"erased"}
    left = parse_added_text(_search(url, org_admin, org, o))
    assert [len(p.get("documents") or p["memories"]) for p in left] == [
        len(facts) - len(few["memories"])
    ]


@pytest.mark.slow
def test_a_held_synced_document_waits_for_its_hold_and_goes_at_the_release(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    url = control_plane_url
    org = unique_org("speaker-added-held")
    e, o = _namespaces()
    _meeting(org, e)
    seed_source(ch_client, org, o, SYNCED)
    uri = f"drive://budget/{uuid.uuid4().hex[:6]}-held"
    _synced(org, o, [uri])
    org_admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    hold = {"org": org, "namespace": o}
    targets = [{"kind": "document", "value": uri}]
    placed = _post(
        url,
        org_admin,
        "knowledge.legal_hold.place",
        {**hold, "reason": "Matter 2026-16", "targets": targets},
    )
    hold_id = placed["hold"]["hold_id"]

    request = {"org": org, "namespaces": [e], "identifiers": {"emails": [EMAIL]}}
    pages = parse_added_text(_search(url, org_admin, org, o))
    answer = _post(url, org_admin, "erasure.speaker_preview", {**request, "added_rows": pages})
    assert [(r["key"], r["label"], r["synced"], r["held"]) for r in answer["added_rows"]] == [
        (uri, "erased_whole", True, True)
    ]
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-6"
    )
    started = _post(url, org_admin, "erasure.request", {"org": org, **body})
    erasure_id = started["erasure_id"]
    status = _finished(url, org_admin, org, erasure_id)
    # Named as waiting, not counted: the hold keeps the document whole, and the census
    # leaves it out.
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert [(r["key"], r["outcome"]) for r in status["added_rows"]] == [(uri, "held")]
    assert status["added_erased"] == {"document": 0, "memory": 0}
    assert _live(url, org_admin, org, o, uri)

    preview = _post(
        url,
        org_admin,
        "knowledge.legal_hold.release",
        {**hold, "hold_id": hold_id, "dry_run": True},
    )
    digest = preview["would_run"]["preview_sha256"]
    _post(
        url,
        org_admin,
        "knowledge.legal_hold.release",
        {**hold, "hold_id": hold_id, "confirm": hold_id, "preview_sha256": digest},
    )
    released = run(lambda: hold_waits.run_released(org, o))
    assert released.finished >= 1 and not released.left, released

    after = _post(url, org_admin, "erasure.status", {"org": org, "erasure_id": erasure_id})
    assert [(r["key"], r["outcome"]) for r in after["added_rows"]] == [(uri, "erased")]
    assert after["added_erased"] == {"document": 1, "memory": 0}, after
    assert after["residue_count"] == 0, after
    assert not _live(url, org_admin, org, o, uri)
    assert parse_added_text(_search(url, org_admin, org, o)) == []

    async def left() -> dict[str, int]:
        """What the released document's removal left, as the census counts an erased
        added document."""
        raw = await speaker_items.values(org, erasure_id, speaker_added.ITEM, o, [uri])
        recorded = speaker_items.loads(raw.get(uri))
        assert (recorded["outcome"], recorded["released"]) == ("held", "erased"), recorded
        return await speaker_documents.deleted_residue(org, o, {uri: str(recorded["doc_id"])})

    assert run(left) == {}
