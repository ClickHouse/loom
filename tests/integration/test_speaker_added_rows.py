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

A defect these fail on: an added row erased from a stale text or labelled from the
file's line, a row listed to a caller who does not read its namespace, a namespace
admin's confirmation that writes past its namespace, an added row left in place or
counted as left by the census, or a receipt that does not name what it erased.

CI runs the file under either memory authority (the ClickHouse parts and
`integration-postgres`). Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
from loom.erasure import parse_added_text, speaker_request_from_preview

from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
PAGE = f"budget review\nowner: {EMAIL}\nreply: thanks, noted"


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _finished(url: str, token: str, org: str, erasure_id: str) -> dict[str, Any]:
    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(_post(url, token, "erasure.status", {"org": org, "erasure_id": erasure_id}))
        return status.get("status") in ("completed", "failed", "abandoned")

    wait_until(done, max_wait=420, interval=2, description="the speaker saga's end")
    return status


def _search(url: str, token: str, org: str, ns: str) -> str:
    """The identifier search's answers in `ns` for the person's email, as its script
    appends them to its file."""
    grep = {"org": org, "namespace": ns, "pattern": EMAIL, "ignore_case": True, "limit": 1000}
    found = _post(url, token, "knowledge.grep", grep)
    every = {"agent": "*", "user_id": "*", "session_id": "*"}
    memories = {"org": org, "namespace": ns, **every, "contains": EMAIL, "offset": 0}
    listed = _post(url, token, "memory.list", memories)
    return f"{json.dumps(found)}\n{json.dumps(listed)}\n"


def test_rows_added_from_the_search_are_erased_only_by_a_caller_who_reaches_them(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    url = control_plane_url
    org = unique_org("speaker-added")
    e, o = f"eng-{uuid.uuid4().hex[:8]}", f"ops-{uuid.uuid4().hex[:8]}"
    weekly = _speakers.source(org, e, "Weekly planning", "recording")

    async def seed() -> None:
        await sources_store.insert_source(weekly)
        await _speakers.meeting(
            weekly,
            "Weekly planning 2026-11-03",
            [("Ana Ruiz", "We ship the export on Friday."), ("Ben Ortiz", "Then the demo.")],
            [ANA, BEN],
        )

    run(seed)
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
    assert [x["text"] for x in rows[memory_id]["lines"]] == [fact]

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
    assert status["added_erased"] == {"document": 1, "memory": 1, "shadow": 0}
    assert status["added_namespaces"] == [o]
    assert parse_added_text(_search(url, org_admin, org, o)) == []
