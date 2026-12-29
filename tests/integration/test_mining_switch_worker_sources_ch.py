"""Decision mining's switch on a source assigned to a worker subject, on the test's own
ClickHouse through the real HTTP transport in this process: a namespace admin turns it on
for a source of selected pages, a mapped site, a table and a push source,
`knowledge.source.list` reads it on and the mining worker mines the thread the source
holds, and off stops it; a writer is refused, the switch sent beside another change of
the source is the worker's to make, a connected or a crawl source is refused, an
assignment whose controls hold no switch mines nothing, and a later assignment of the
source keeps its switch."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.fixtures.mining_sources import (
    DIGEST,
    NAME,
    READERS,
    WORKER,
    assign,
    decision_sources,
    mine,
    mining_rows,
    post,
    send,
    switch,
    thread,
)
from tests.integration import _in_process
from tests.integration._resources import grant_row, grant_rows, seed_namespaces, unique_org
from tests.integration._sources import put_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

HOME = "fleet-scout"
HOST_ADMIN = "nadia"
# An issue thread's comments: each a sentence the model reads as a decision and its reason.
SAID = [
    ("2026-02-01T09:00:00+00:00", "We keep the nightly export in Parquet. Readers load it."),
    ("2026-02-01T10:00:00+00:00", "Compaction runs after the export. It halves the files."),
]


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mining_quiet_period_seconds", 0)
    async with _in_process.served(monkeypatch) as client:
        yield client


async def _listed(client: httpx.AsyncClient, token: str, org: str) -> dict[str, Any]:
    answer = await post(client, token, "knowledge.source.list", {"org": org, "namespace": HOME})
    assert answer.status_code == 200, answer.text[:300]
    (entry,) = [s for s in answer.json()["sources"] if s["name"] == NAME]
    return dict(entry)


@pytest.mark.parametrize("reader", sorted(READERS))
async def test_an_admin_turns_mining_on_and_off_for_a_worker_source(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    reader: str,
) -> None:
    """Fails when an assigned source mines before a namespace admin turns its switch on,
    the list does not read the switch as set, the mining worker does not mine the source's
    thread once it is on, or mines a thread sent after it is turned off."""
    org = worker_source_org(unique_org(f"mine-{reader.replace('_', '-')}"))
    admin, worker = await assign(served, mint_test_token, ch_client, org, HOME, reader=reader)
    await send(served, worker, org, HOME, [thread("ENG-1", "Export format", SAID)], reader=reader)
    # Stored with no switch in its controls, as an assignment made before the switch was
    # a worker source's: it reads off and mines nothing.
    assert (await _listed(served, admin, org))["mine_decisions"] is False
    assert (await mine(org)).mined == 0 and mining_rows(ch_client, org) == {}

    on = await switch(served, admin, org, HOME, True)
    assert on.status_code == 200, on.text[:300]
    assert (await _listed(served, admin, org))["mine_decisions"] is True
    mined = await mine(org)
    assert (mined.mined, mined.failed, mined.errors) == (1, 0, [])
    [(uri, row)] = mining_rows(ch_client, org).items()
    assert row == ("mined", "", "issue")
    assert {d["source_uri"] for d in decision_sources(ch_client, org, HOME)} == {uri}

    off = await switch(served, admin, org, HOME, False)
    assert off.status_code == 200, off.text[:300]
    assert (await _listed(served, admin, org))["mine_decisions"] is False
    later = [thread("ENG-2", "Retention", SAID)]
    await send(served, worker, org, HOME, later, reader=reader)
    assert (await mine(org)).mined == 0
    assert list(mining_rows(ch_client, org)) == [uri]


async def test_a_writer_is_refused_and_the_switch_beside_another_change_is_the_workers(
    served: httpx.AsyncClient, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a writer of the namespace turns a worker source's mining on, or an update
    that turns it on beside another field of the source is not refused as the worker's to
    make, or either writes the switch."""
    org = worker_source_org(unique_org("mine-refused"))
    admin, _worker = await assign(served, mint_test_token, ch_client, org, HOME)
    writer = str(mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes"))
    refused = await switch(served, writer, org, HOME, True)
    assert refused.status_code == 403, refused.text[:300]
    assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    body = {"org": org, "namespace": HOME, "name": NAME, "mine_decisions": True}
    beside = await post(served, admin, "knowledge.source.update", {**body, "repo": "acme/widgets"})
    assert beside.status_code == 422, beside.text[:300]
    assert beside.json()["detail"]["code"] == "SOURCE_WORKER_OWNED"
    assert (await _listed(served, admin, org))["mine_decisions"] is False


@pytest.mark.parametrize(
    ("mode", "why"),
    [
        ("connected", "A person's connected account is never mined for decisions."),
        # A crawl source takes no kind options, so it is a rolling Drive source.
        (
            "crawl",
            "A rolling Drive source's copies are derived again within its rolling_days "
            "window and a decision would outlive them, so its documents are not mined.",
        ),
    ],
    ids=["connected", "crawl"],
)
async def test_a_connected_or_crawl_source_is_refused(
    served: httpx.AsyncClient, mint_test_token: Any, ch_client: Any, mode: str, why: str
) -> None:
    """Fails when mining may be turned on for a person's connected account, or for a crawl
    source, whose copies are derived again within its rolling window."""
    from server.core.ch import get_client

    org, name = unique_org(f"mine-{mode}"), f"{mode}-docs"
    seed_namespaces(ch_client, [{"org": org, "namespace": HOME, "owner_email": "o@example.com"}])
    await grant_rows(get_client(), [grant_row(org, HOME, HOST_ADMIN, "admin")])
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": HOME,
            "name": name,
            "source_id": str(uuid.uuid4()),
            "kind": "gdrive",
            "config_json": json.dumps({"folder_ids": ["folder-1"]}),
            "credential_mode": mode,
            "access": "mirrored",
            "created_by": "alice",
            "active": True,
        },
    )
    admin = str(mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST_ADMIN))
    refused = await switch(served, admin, org, HOME, True, name=name)
    assert refused.status_code == 422, refused.text[:300]
    assert (refused.json()["detail"]["code"], refused.json()["detail"]["message"]) == (
        "BAD_CONFIG",
        why,
    )


async def test_a_later_assignment_keeps_the_switch(
    served: httpx.AsyncClient, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a later `worker_assign` of the source, which rewrites its registration,
    turns its mining off."""
    org = worker_source_org(unique_org("mine-reassign"))
    admin, worker = await assign(served, mint_test_token, ch_client, org, HOME)
    assert (await switch(served, admin, org, HOME, True)).status_code == 200
    again = await post(
        served,
        admin,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": HOME,
            "name": NAME,
            "worker_subject": WORKER,
            "reader": "pages",
            "ref": f"{NAME}-1",
            "generation": 2,
            "profile_digest": DIGEST,
            "selection": "selected",
            "items": [{"id": "page-1"}, {"id": "page-2"}, {"id": "page-3"}],
        },
    )
    assert again.status_code == 200, again.text[:300]
    assert (await _listed(served, admin, org))["mine_decisions"] is True
    await send(served, worker, org, HOME, [thread("ENG-3", "Export format", SAID)])
    assert (await mine(org)).mined == 1
