"""The mining sources of the decision mining tests, on the test's own ClickHouse through
the real HTTP transport in this process: a source of each reader whose sources mine (a
pages, a mapped, a table and a push source) assigned to a worker subject, alone or
several in one namespace, its documents sent through the worker turn ops, its switch
turned by a namespace admin, and one mining pass over an org's sources, its discovery
and its ripe rows, as the `decision_mining` worker runs it for that org. The model is
the deployment's (the fake provider in CI). A native source's case seeds its own source
and its sync's documents (`tests/integration/test_source_sync_mining_moved.py`)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import httpx

from server.knowledge.domain.assigned_source import PUSH_PROFILE_DIGEST
from tests.integration._resources import grant_row, grant_rows, past_rate_limit, seed_namespaces

if TYPE_CHECKING:
    from server.knowledge.app.decision_mining import MiningPassResult

WORKER = "sa:fleet:scout"
HOST = "host-control"
DIGEST = "ab" * 32
NAME = "notes"
# The body of an assignment of each reader whose sources mine: a source of selected
# pages, a mapped site, a table the owner keeps and documents the owner's service sends.
READERS: dict[str, dict[str, Any]] = {
    "pages": {"selection": "selected", "items": [{"id": "page-1"}, {"id": "page-2"}]},
    "http_mapped": {"selection": "listed", "items": [{"id": "pages"}]},
    "table": {"selection": "listed", "items": [{"id": "records"}]},
    "push": {"selection": "listed", "items": [{"id": "*"}], "profile_digest": PUSH_PROFILE_DIGEST},
}
ANA = {"name": "Ana Ruiz", "email": "ana.ruiz@example.com", "non_human": False}
BEN = {"name": "Ben Ode", "email": "ben.ode@example.com", "non_human": False}


async def post(client: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]) -> Any:
    return await past_rate_limit(
        lambda: client.post(
            f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60.0
        )
    )


def digest_of(reader: str) -> str:
    return str(READERS[reader].get("profile_digest", DIGEST))


async def assign(
    client: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    org: str,
    home: str,
    *,
    reader: str = "pages",
    name: str = NAME,
    **assignment: Any,
) -> tuple[str, str]:
    """`home`, the home of the agent whose subject is `WORKER`, holding the source `name`
    of `reader` assigned to it: the token of a namespace admin, and the worker's."""
    from server.core.ch import get_client

    seed_namespaces(
        ch_client,
        [{"org": org, "namespace": home, "owner_email": WORKER, "tags": ["machine:fleet"]}],
    )
    await grant_rows(get_client(), [grant_row(org, home, WORKER, "admin")])
    admin = str(
        mint_test_token(
            org=org, namespaces=[home], roles=["admin"], subject=HOST, is_service_account=False
        )
    )
    body = {
        "org": org,
        "namespace": home,
        "name": name,
        "worker_subject": WORKER,
        "upstream_rights": "none",
        "reader": reader,
        "ref": f"{name}-1",
        "generation": 1,
        "profile_digest": DIGEST,
        **READERS[reader],
        **assignment,
    }
    shown = await post(client, admin, "knowledge.source.worker_assign_preview", body)
    assert shown.status_code == 200, shown.text[:300]
    # The acknowledgement of its readers a mapped site's source needs.
    ack = {"collection_wide_ack": shown.json()["ack_hash"]} if shown.json()["ack_hash"] else {}
    made = await post(client, admin, "knowledge.source.worker_assign", {**body, **ack})
    assert made.status_code == 200, made.text[:300]
    worker = str(mint_test_token(org=org, namespaces=[home], roles=["writer"], subject=WORKER))
    return admin, worker


async def switch(
    client: httpx.AsyncClient, token: str, org: str, home: str, on: bool, name: str = NAME
) -> Any:
    """`knowledge.source.update` turning the source's mining on or off."""
    body = {"org": org, "namespace": home, "name": name, "mine_decisions": on}
    return await post(client, token, "knowledge.source.update", body)


def source_name(reader: str) -> str:
    """The name `assign_each` gives the source of `reader`."""
    return reader.replace("_", "-")


async def assign_each(
    client: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    org: str,
    home: str,
    readers: Sequence[str],
) -> str:
    """`home` holding a mining source of each of `readers`, named after it (`source_name`),
    all assigned to the worker whose subject is `WORKER`: the worker's token."""
    worker = ""
    for reader in readers:
        name = source_name(reader)
        admin, worker = await assign(
            client, mint_test_token, ch_client, org, home, reader=reader, name=name
        )
        turned = await switch(client, admin, org, home, True, name=name)
        assert turned.status_code == 200, turned.text[:300]
    return worker


def thread(document_id: str, title: str, comments: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """A put of an issue thread's record: `title`, opened by Ana, and each comment
    (when, as an ISO time; what was said) by Ben, its link the issue's with an anchor."""
    from server.knowledge.domain import issue_thread

    url = f"https://tracker.example.com/{document_id}"
    record = {
        "number": document_id,
        "title": title,
        "author": ANA,
        "opened_at": comments[0][0] if comments else "2026-02-01T09:00:00+00:00",
        "url": url,
        "body": "",
        "comments": [
            {"author": BEN, "created_at": at, "url": f"{url}#c{n}", "body": said}
            for n, (at, said) in enumerate(comments, 1)
        ],
    }
    text = json.dumps(record)
    return {
        "document_id": document_id,
        "revision": "r1",
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "title": "",
        "mime_type": issue_thread.MEDIA_TYPE,
        "payload": text,
    }


def page(document_id: str, text: str, revision: str = "r1", **fields: Any) -> dict[str, Any]:
    """A put of `text` as the page `document_id`."""
    return {
        "document_id": document_id,
        "revision": revision,
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "title": f"Page {document_id}",
        "mime_type": "text/markdown",
        "payload": text,
        **fields,
    }


async def send(
    client: httpx.AsyncClient,
    worker: str,
    org: str,
    home: str,
    puts: Sequence[dict[str, Any]],
    *,
    reader: str = "pages",
    name: str = NAME,
    gone: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """One turn of the worker on the source, which a writer asks for: a claim, each put of
    `puts`, and a commit that ends it reporting the documents `gone`; each put's answer."""
    named = {"org": org, "namespace": home, "name": name}
    asked = await post(client, worker, "knowledge.source.sync_now", named)
    assert asked.status_code == 200, asked.text[:300]
    poll = {"org": org, "readers": [reader], "profile_digests": [digest_of(reader)]}
    claimed = await post(client, worker, "knowledge.source.worker.claim", poll)
    assert claimed.status_code == 200, claimed.text[:300]
    assert claimed.json()["status"] == "claimed", claimed.text[:300]
    at = {**named, "claim": claimed.json()["claim"]}
    answers = []
    for body in puts:
        put = await post(client, worker, "knowledge.source.worker.put", {**at, **body})
        assert put.status_code == 200, put.text[:300]
        answers.append(put.json())
    last = {
        "seq": 1,
        "done": True,
        "observations": [{"document_id": d, "kind": "gone"} for d in gone],
    }
    ended = await post(client, worker, "knowledge.source.worker.commit", {**at, **last})
    assert ended.status_code == 200, ended.text[:300]
    return answers


async def mine(
    org: str, *, only: str = "", uploads: Sequence[str] = (), deadline_s: float = 600.0
) -> MiningPassResult:
    """One mining pass over the org's active sources, or over its source named `only` in
    an org other tests share, and over the uploads of its namespaces `uploads`: its
    discovery, its ripe rows, then the counts the list reads."""
    from server.knowledge.app import decision_mining
    from server.knowledge.domain import mining
    from server.knowledge.store import sources as source_store

    found = [
        s
        for s in await source_store.active_sources_of(org)
        if mining.eligible(s) and (not only or s.name == only)
    ]
    result = decision_mining.MiningPassResult()
    sources = await decision_mining.mining_sources(org, found, uploads)
    clock = decision_mining.PassClock.starting(deadline_s)
    ready = await decision_mining.discover(org, sources, clock, result)
    await decision_mining.mine_batch(org, ready, clock, result)
    await decision_mining.keep_counts(org, sources, result)
    return result


def mining_rows(ch_client: Any, org: str) -> dict[str, tuple[str, str, str]]:
    """The org's mining rows: address -> (state, reason, origin)."""
    rows = ch_client.query(
        "SELECT source_uri, state, reason, origin FROM loom.decision_mining FINAL "
        "WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    return {uri: (state, reason, origin) for uri, state, reason, origin in rows}


def mining_owners(ch_client: Any, org: str) -> dict[str, str]:
    """The org's mining rows: address -> the id of the source that holds the row."""
    rows = ch_client.query(
        "SELECT source_uri, toString(source_id) FROM loom.decision_mining FINAL "
        "WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    return {uri: source_id for uri, source_id in rows}


def decision_sources(ch_client: Any, org: str, home: str) -> list[dict[str, Any]]:
    """The org's live decisions' source rows in `home`: address, origin, speaker, said
    time and quotes."""
    rows = ch_client.query(
        "SELECT source_uri, origin, speaker, said_at, quotes FROM loom.decision_sources FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state = 'live'",
        parameters={"org": org, "ns": home},
    ).named_results()
    return [dict(r) for r in rows]
