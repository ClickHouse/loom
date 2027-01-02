"""knowledge.suites.decision_sample on the real schema: a namespace admin draws a task of
documents per origin by a stated rule, each origin by its own share, reads its progress
and items, closes it, and draws the same items again with the same seed. Each origin's
mined decisions are drawn by its own share too, each under the item it was first said in,
and an item is hidden once the decision it sampled is purged while another writer's
record holds its key. A second draw while a task is open is refused; a writer, and an
admin of another namespace, are refused as for a namespace that holds nothing; a
namespace that never drew answers `none` and writes nothing. A privacy removal of a
sampled document deletes its rows, and a namespace erasure every row of the namespace,
with the census at 0. A mirrored source's document is drawn as a per-item item: the admin
its access list names reads it as the namespace's, an admin it leaves out reads only its
count, and an erasure of the mirror takes its row.

Documents, decisions with their edges, and the removals run in-process; the op goes to
the server. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration import _lineage as lineage
from tests.integration._resources import auth_on, auth_on_sync, unique_org

NAME = "knowledge.suites.decision_sample"
OP = f"/v1/{NAME}"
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
            memory_key, version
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
    assert out["next_cursor"] == ""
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


# The metadata an edge reads its origin from.
TRANSCRIPT = {"ingested_format": "transcript"}
SLACK = {"source_kind": "slack", "source_item_type": "slack_thread"}


def _said(origin: dict[str, str], source: str, at: datetime) -> dict[str, Any]:
    """The metadata of a document of `source` with `origin`'s keys, said at `at`."""
    return {**origin, "source_modified_at": at.isoformat(), "_tags": [f"source:{source}"]}


async def _decided(org: str, namespace: str, scenario: str, *said: tuple[str, Any]) -> str:
    """A decision the extractor holds in `namespace`, with a live edge to each document
    (address, metadata) of `said`, at revision 1; its key."""
    outcome = f"We settle the {scenario} plan."
    citation = f"knowledge:{namespace}/{said[0][0]}#{scenario}"
    key = await lineage.record_as_extractor(org, namespace, citation, scenario, outcome)
    for uri, metadata in said:
        await lineage.record_mined(org, namespace, key, namespace, uri, scenario, outcome, metadata)
    return key


async def test_a_draw_takes_each_origins_mined_decisions_by_where_each_was_first_said(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when an origin's precision share is crowded out by another's, a decision is
    drawn under an edge other than its first by item time, a decision of a source the
    draw does not take is drawn, or an item does not name its decision's row, the
    document it was first said in, or the people fields its mined version states."""
    from server.memory.app.decision_sample import people_stated

    ns, uris = await _namespace(org, meetings=2, threads=2)
    meetings, threads = uris[:2], uris[2:]
    start = lineage.MEETING_START
    met = [
        await _decided(
            org,
            ns,
            f"meeting {n}",
            (meetings[n % 2], _said(TRANSCRIPT, "calls", start + timedelta(hours=n))),
        )
        for n in range(4)
    ]
    chat = await _decided(org, ns, "thread", (threads[0], _said(SLACK, "slack", start)))
    # Said in a meeting, and a day before in a chat thread: drawn as the thread's.
    both = await _decided(
        org,
        ns,
        "rollout",
        (meetings[0], _said(TRANSCRIPT, "calls", start + timedelta(days=1))),
        (threads[1], _said(SLACK, "slack", start - timedelta(days=1))),
    )
    # Said in a source the namespace does not hold, which no draw takes.
    unheld = await _decided(org, ns, "notes", (threads[0], _said(SLACK, "notes", start)))

    admin = _person(mint_test_token, org, ns)
    rule = {**RULE, "precision_per_origin": 3, "documents_per_origin": 0}
    drawn = await _ok(client, admin, org, ns, action="draw", rule=rule)
    meeting, chats = drawn["origins"]["meeting"], drawn["origins"]["chat"]
    assert (meeting["precision_drawn"], meeting["short"]) == (3, 0), meeting
    assert (chats["precision_drawn"], chats["short"]) == (2, 1), chats

    items = {i["memory_key"]: i for i in await _items(client, admin, org, ns)}
    assert {i["item_kind"] for i in items.values()} == {"precision"}
    drawn_meetings = {k for k, i in items.items() if i["origin"] == "meeting"}
    assert len(drawn_meetings) == 3 and drawn_meetings <= set(met), drawn_meetings
    assert {k for k, i in items.items() if i["origin"] == "chat"} == {chat, both}
    assert unheld not in items
    assert (items[both]["source_uri"], items[both]["revision"]) == (threads[1], 1)
    heads = await lineage.rows(org, ns)
    for key, item in items.items():
        assert item["memory_id"] == heads[key]["memory_id"], item
        assert (item["set_id"], item["access"]) == (item["item_id"], "namespace"), item

    # Each drawn decision's record is read, and its row holds what the record states.
    stated = await people_stated(org, [(ns, k) for k in items])
    for row in await _rows(org, ns):
        if row["row_kind"] == "item":
            assert row["item_namespace"] == ns, row
            assert json.loads(row["body"]) == stated[(ns, row["memory_key"])], row


async def test_a_decision_purged_while_another_writer_holds_its_key_is_hidden(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a precision item is hidden while the decision it sampled is live beside
    another writer's active record of its key, or listed once that decision is purged
    while the other record holds the key: the reply would name the purged decision's id
    beside its key and document."""
    from server.memory.app import decision_purge
    from server.memory.domain.lineage import EXTRACTOR_AGENT
    from server.memory.store import memory_rows_by_identity_keys

    ns, (meeting,) = await _namespace(org, meetings=1, threads=0)
    said = _said(TRANSCRIPT, "calls", lineage.MEETING_START)
    key = await _decided(org, ns, "storage", (meeting, said))
    admin = _person(mint_test_token, org, ns)
    rule = {**RULE, "origins": ["meeting"], "precision_per_origin": 1, "documents_per_origin": 0}
    await _ok(client, admin, org, ns, action="draw", rule=rule)
    (item,) = await _items(client, admin, org, ns)
    sampled = (await lineage.rows(org, ns))[key]["memory_id"]
    assert (item["memory_key"], item["memory_id"]) == (key, sampled), item

    # A person records the decision of the same category and scenario: the same key.
    writer = _person(mint_test_token, org, ns, role="writer")
    body = {
        "org": org,
        "namespace": ns,
        "agent": "ada",
        "category": "design:fake",
        "scenario": "storage",
        "reasoning": "We settle the storage plan.",
        "outcome": "We settle the storage plan.",
        "confidence": 0.9,
    }
    recorded = await client.post(
        "/v1/decision.record", json=body, headers={"Authorization": f"Bearer {writer}"}
    )
    assert recorded.status_code == 200, recorded.text[:600]
    assert recorded.json()["memory_key"] == key
    # Both writers' rows hold the key; `ada`'s record is the active one.
    assert await _items(client, admin, org, ns) == [item]

    for _ in range(60):
        if await decision_purge.purge_decisions(
            org,
            [(ns, EXTRACTOR_AGENT, "-", "-", key)],
            cause="retention",
            pass_id="p_strata",
            vectors="now",
        ):
            break
        await asyncio.sleep(0.5)
    else:
        raise AssertionError("the sampled decision never read purged")
    assert key not in await lineage.rows(org, ns)
    other = (org, ns, "ada", "-", "-", key)
    assert other in await memory_rows_by_identity_keys([other], sequential=True)

    out = await _ok(client, admin, org, ns, action="get", include_items=True)
    assert (out["items"], out["next_cursor"]) == ([], ""), out
    assert "hidden_items" not in out, "nothing counts the item the reader is not shown"
    assert out["origins"]["meeting"]["precision_drawn"] == 1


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


def _strata(ch_client: Any, org: str, namespace: str) -> list[dict[str, Any]]:
    """The task's rows of the namespace as ClickHouse holds them, read synchronously."""
    rows = ch_client.query(
        "SELECT row_kind, item_namespace, per_item FROM loom.decision_strata FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} ORDER BY row_kind, item_id",
        parameters={"org": org, "ns": namespace},
    ).named_results()
    return [dict(r) for r in rows]


def test_a_per_item_document_reads_as_the_namespace_to_the_admin_its_list_names(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    worker_source_org: Callable[[str], str],
) -> None:
    """Fails when a mirrored source's document is not drawn, is listed to an admin its
    access list leaves out or named in their answer, is not listed to the admin it names,
    or reads as its mirror; or when an erasure of the mirror leaves the item's row or takes
    the task's own."""
    from tests.integration.fixtures.access import READER, Principal, access, leak_probe

    if not auth_on_sync(control_plane_url):
        pytest.skip("who reads a mirrored copy is checked only where sign-in is required")
    probe = leak_probe(
        control_plane_url,
        mint_test_token,
        ch_client,
        worker_source_org,
        listed=access(READER.email),
    )
    listed, unlisted = Principal(READER.name, ("admin",)), Principal("dee", ("admin",))
    now = datetime.now(UTC)
    rule = {
        **RULE,
        "origins": ["document"],
        "since": (now - timedelta(days=1)).isoformat(),
        "until": (now + timedelta(days=1)).isoformat(),
    }
    drawn = probe.read(listed, NAME, {"action": "draw", "rule": rule})
    assert drawn.status_code == 200, drawn.text[:600]
    assert drawn.json()["origins"]["document"]["documents_drawn"] == 1, drawn.text[:600]
    item, task = _strata(ch_client, probe.org, probe.namespace)
    assert (item["row_kind"], item["per_item"], task["row_kind"]) == ("item", 1, "task")
    mirror = item["item_namespace"]
    assert mirror not in ("", probe.namespace)

    def page(principal: Principal) -> Any:
        got = probe.read(principal, NAME, {"action": "get", "include_items": True})
        assert got.status_code == 200, got.text[:600]
        return got

    shown = page(listed)
    assert [(i["namespace"], i["access"], i["source_uri"]) for i in shown.json()["items"]] == [
        (probe.namespace, "per_item", probe.address)
    ]
    hidden = page(unlisted)
    assert (hidden.json()["items"], hidden.json()["next_cursor"]) == ([], "")
    assert "hidden_items" not in hidden.json()
    assert probe.address not in hidden.text
    assert all(mirror not in r.text for r in (drawn, shown, hidden))

    # The turn ends first: an erasure waits out a source whose turn is running.
    probe.worker.commit({"listed": 1})
    platform = mint_test_token(org=probe.org, namespaces=["*"], roles=["platform_admin"])
    erased = httpx.post(
        f"{control_plane_url}/v1/erasure.request",
        json={
            "org": probe.org,
            "scope_type": "namespace",
            "scope_value": mirror,
            "requester": "ops@example.com",
        },
        headers={"Authorization": f"Bearer {platform}"},
        timeout=180,
    )
    assert erased.status_code == 200, erased.text[:400]
    assert erased.json()["status"] == "completed", erased.text[:400]
    assert [r["row_kind"] for r in _strata(ch_client, probe.org, probe.namespace)] == ["task"]
