"""knowledge.suites.decision_sample on the real schema: a namespace admin draws a task of
documents per origin by a stated rule, each origin by its own share, reads its progress
and items, closes it, and draws the same items again with the same seed. A second draw
while a task is open is refused; a writer, and an admin of another namespace, are refused
as for a namespace that holds nothing; a namespace that never drew answers `none` and
writes nothing. A privacy removal of a sampled document deletes its rows, and a namespace
erasure every row of the namespace, with the census at 0.

Documents and the removals run in-process; the op goes to the server. Skips without
LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration import _lineage as lineage
from tests.integration._resources import auth_on, unique_org

pytestmark = pytest.mark.asyncio

OP = "/v1/knowledge.suites.decision_sample"
SINCE = lineage.MEETING_START - timedelta(days=30)
# Every document of the module is dated within it.
RULE = {
    "origins": ["meeting", "chat"],
    "precision_per_origin": 0,
    "documents_per_origin": 2,
    "linked": False,
    "since": SINCE.isoformat(),
    "until": (SINCE + timedelta(days=366)).isoformat(),
    "seed": 4821,
}


@pytest.fixture
async def org(ch_client: Any, control_plane_url: str) -> str:
    """A fresh org, with this process's client connected for the in-process writes."""
    from server.core.ch import get_client

    if not await auth_on(control_plane_url):
        pytest.skip("who may draw is decided by the token: needs a server with auth on")
    await get_client().connect()
    return unique_org("strata")


@pytest.fixture
async def client(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120.0) as c:
        yield c


def _person(mint: Callable[..., str], org: str, namespace: str, role: str = "admin") -> str:
    return mint(
        org=org,
        namespaces=[namespace],
        roles=[role],
        subject=f"owner-{uuid.uuid4().hex[:6]}@example.com",
        is_service_account=False,
    )


async def _call(
    client: httpx.AsyncClient, token: str, org: str, namespace: str, **body: Any
) -> httpx.Response:
    return await client.post(
        OP,
        json={"org": org, "namespace": namespace, **body},
        headers={"Authorization": f"Bearer {token}"},
    )


async def _ok(
    client: httpx.AsyncClient, token: str, org: str, namespace: str, **body: Any
) -> dict[str, Any]:
    r = await _call(client, token, org, namespace, **body)
    assert r.status_code == 200, r.text[:600]
    out: dict[str, Any] = r.json()
    return out


async def _namespace(org: str, meetings: int = 3, threads: int = 1) -> tuple[str, list[str]]:
    """A namespace holding `meetings` recorded meetings of the `calls` source and
    `threads` chat threads of the `slack` source, both registered; its name and the
    documents' addresses."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    ns = f"strata-{uuid.uuid4().hex[:8]}"
    await sources.insert_source(
        KnowledgeSource(
            org=org, namespace=ns, name="slack", kind="slack", source_id=str(uuid.uuid4())
        )
    )
    uris = [
        await lineage.add_meeting(org, ns, start=lineage.MEETING_START + timedelta(hours=n))
        for n in range(meetings)
    ]
    uris += [await lineage.add_thread(org, ns) for _ in range(threads)]
    return ns, uris


async def _rows(org: str, namespace: str, final: bool = True) -> list[dict[str, Any]]:
    from server.core.ch import get_client

    got = await get_client().query_all(
        f"""SELECT row_kind, item_id, state, body, expires_at, item_namespace, source_uri,
            version
        FROM loom.decision_strata {"FINAL" if final else ""}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
        ORDER BY row_kind, item_id""",
        {"org": org, "ns": namespace},
    )
    return [dict(r) for r in got]


async def _items(
    client: httpx.AsyncClient, token: str, org: str, namespace: str
) -> list[dict[str, Any]]:
    out = await _ok(client, token, org, namespace, action="get", include_items=True, limit=100)
    assert out["hidden_items"] == 0 and out["next_cursor"] == ""
    items: list[dict[str, Any]] = out["items"]
    return items


async def test_a_draw_takes_each_origins_own_share_and_the_seed_draws_it_again(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when an origin's share is crowded out by another's, an item is read past
    the admin's reach, a second draw is not refused while the task is open, a close
    changes the task's rule or expiry or a second close writes, or the same seed draws
    other items."""
    ns, uris = await _namespace(org)
    admin = _person(mint_test_token, org, ns)
    drawn = await _ok(client, admin, org, ns, action="draw", rule=RULE)
    assert drawn["state"] == "open" and drawn["rule"]["seed"] == RULE["seed"]
    assert drawn["rule_text"].startswith("Per origin (meeting, chat), the first 0 mined")
    meeting, chat = drawn["origins"]["meeting"], drawn["origins"]["chat"]
    assert (meeting["documents_drawn"], meeting["short"]) == (2, 0), meeting
    assert (chat["documents_drawn"], chat["short"]) == (1, 1), chat
    assert meeting["left"] == chat["left"] == 0

    items = await _items(client, admin, org, ns)
    assert len(items) == 3
    assert {(i["namespace"], i["access"], i["item_kind"]) for i in items} == {
        (ns, "namespace", "labelling")
    }
    assert {i["source_uri"] for i in items} <= set(uris)
    assert all(i["set_id"] == i["item_id"] and i["memory_id"] == "" for i in items)

    again = await _call(client, admin, org, ns, action="draw", rule=RULE)
    assert again.status_code == 409, again.text[:400]
    detail = again.json()["detail"]
    assert (detail["reason"], detail["task_id"]) == ("task_open", drawn["task_id"])

    (before,) = [r for r in await _rows(org, ns) if r["row_kind"] == "task"]
    closed = await _ok(client, admin, org, ns, action="close", task_id=drawn["task_id"])
    assert closed["state"] == "closed" and closed["rule"] == drawn["rule"]
    (after,) = [r for r in await _rows(org, ns) if r["row_kind"] == "task"]
    assert (after["state"], after["body"], after["expires_at"]) == (
        "closed",
        before["body"],
        before["expires_at"],
    )
    twice = await _ok(client, admin, org, ns, action="close")
    assert (twice["task_id"], twice["state"]) == (drawn["task_id"], "closed")
    (unchanged,) = [r for r in await _rows(org, ns) if r["row_kind"] == "task"]
    assert unchanged["version"] == after["version"], "a second close wrote the task again"

    redrawn = await _ok(client, admin, org, ns, action="draw", rule=RULE)
    assert redrawn["task_id"] != drawn["task_id"]
    assert {i["source_uri"] for i in await _items(client, admin, org, ns)} == {
        i["source_uri"] for i in items
    }


async def test_a_privacy_removal_and_a_namespace_erasure_take_the_rows(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a privacy removal of a sampled document leaves a row of its address, or
    takes another's, or when a namespace erasure leaves a row of the namespace or
    completes with residue in the table."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import handlers
    from server.knowledge.api.models_knowledge import KnowledgeDeleteInput
    from server.knowledge.app.writes import handle_knowledge_delete
    from server.knowledge.store import document_purge
    from server.knowledge.store import documents as documents_repo

    ns, _ = await _namespace(org, meetings=2, threads=0)
    admin = _person(mint_test_token, org, ns)
    rule = {**RULE, "origins": ["meeting"]}
    await _ok(client, admin, org, ns, action="draw", rule=rule)
    removed, kept = sorted({r["source_uri"] for r in await _rows(org, ns) if r["source_uri"]})

    head = await documents_repo.get_one(org, ns, removed)
    assert head is not None
    await handle_knowledge_delete(KnowledgeDeleteInput(org=org, namespace=ns, source_uri=removed))
    removal = {
        "removed_doc_ids": {removed: [head.doc_id]},
        "removed_at": {removed: datetime.now(UTC).replace(tzinfo=None)},
    }
    left = await document_purge.residue_by_uri(org, ns, [removed], **removal)
    assert left[removed].get("loom.decision_strata", 0) >= 1, left
    result = await document_purge.purge_documents(org, ns, [removed], vectors="now", **removal)
    assert result.done == [removed]
    residue = await document_purge.residue_by_uri(org, ns, [removed], **removal)
    assert "loom.decision_strata" not in residue.get(removed, {}), residue
    addresses = {r["source_uri"] for r in await _rows(org, ns) if r["source_uri"]}
    assert addresses == {kept}

    out = await handlers.handle_erasure_request(
        ErasureRequestInput(
            org=org,
            scope_type="namespace_list",
            scope_value=json.dumps({"namespaces": [ns], "purge": True, "external": False}),
            requester="strata-test",
            purge=True,
            external=False,
        )
    )
    assert out.status == "completed", out
    assert out.residue.get("loom.decision_strata", 0) == 0, out.residue
    assert await _rows(org, ns) == []


async def test_a_writer_is_refused_and_a_namespace_that_never_drew_answers_none(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a writer reaches the op, or when a get or close on a namespace with no
    task answers other than `none` or writes a row."""
    ns = f"strata-none-{uuid.uuid4().hex[:6]}"
    writer = _person(mint_test_token, org, ns, role="writer")
    refused = await _call(client, writer, org, ns, action="get")
    assert refused.status_code == 403, refused.text[:400]

    admin = _person(mint_test_token, org, ns)
    for action in ("get", "close"):
        out = await _ok(client, admin, org, ns, action=action, task_id="")
        assert (out["state"], out["task_id"], out["origins"]) == ("none", "", {}), out
    named = await _call(client, admin, org, ns, action="get", task_id="f" * 32)
    assert named.status_code == 404, named.text[:400]
    assert await _rows(org, ns, final=False) == []


async def test_knowledge_suites_decision_sample_out_of_reach_answers_as_missing(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """An admin of another namespace reading or drawing the task of a namespace that has
    one is refused as for a namespace that holds nothing, naming no task, and the task
    stays as it was."""
    ns, _ = await _namespace(org, meetings=1, threads=0)
    owner = _person(mint_test_token, org, ns)
    drawn = await _ok(client, owner, org, ns, action="draw", rule=RULE)
    before = await _rows(org, ns)

    other = f"strata-other-{uuid.uuid4().hex[:6]}"
    theirs_admin = _person(mint_test_token, org, other)
    empty = f"strata-empty-{uuid.uuid4().hex[:6]}"

    def refusal(r: httpx.Response, namespace: str) -> tuple[int, str, str]:
        detail = r.json()["detail"]
        return r.status_code, detail["code"], detail["message"].replace(namespace, "<ns>")

    for body in ({"action": "get", "include_items": True}, {"action": "close"}):
        theirs = await _call(client, theirs_admin, org, ns, **body)
        absent = await _call(client, theirs_admin, org, empty, **body)
        assert theirs.status_code == 403, theirs.text[:400]
        assert refusal(theirs, ns) == refusal(absent, empty)
        assert drawn["task_id"] not in theirs.text
    assert await _rows(org, ns) == before
