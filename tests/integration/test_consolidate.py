"""`knowledge.source.consolidate` on the test's own stores, through the real HTTP transport in
this process on a server that requires a token: the Duplicates rows of two registrations of
one page store workspace, a dry run's counts read from the documents table, who loses reach
and the grant offered on the survivor's namespace, a confirm refused without the dry run's
hash, and one sent with it that retires the duplicate and is answered the same when sent
again; and a caller out of reach answered as for a missing source."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio

from server.core import instances
from tests.integration import _in_process
from tests.integration._resources import grant_rows, seed_namespaces, unique_org
from tests.integration._sources import put_source

OP = "/v1/knowledge.source.consolidate"
LIST = "/v1/knowledge.source.list_org"
TENANT = "notion:ws-acme"
ADMIN = "oa@example.com"
READER = "reader@example.com"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The real operations, gates, handlers and request tail on a server that requires a
    token, in this process, beside this process's ClickHouse client."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import httpx

    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(instances, "fleet_state", every_replica_current)
    async with _in_process.stores():
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    set_current_auth(None)


async def _post(client: Any, path: str, bearer: str, body: dict[str, Any]) -> Any:
    return await client.post(
        path, json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=120.0
    )


def _source(ch_client: Any, org: str, ns: str, name: str) -> str:
    source_id = str(uuid.uuid4())
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ns,
            "name": name,
            "source_id": source_id,
            "kind": "notion",
            "config_json": "{}",
            "options_json": json.dumps({"tenant_key": TENANT}),
            "credential_enc": "not-a-sealed-value",
            "created_by": ADMIN,
            "active": True,
        },
    )
    return source_id


async def _documents(org: str, ns: str, name: str, uris: list[str]) -> None:
    """A live shared copy of each of `uris` in `ns`, marked as `name`'s."""
    from server.core.ch import get_client

    now = datetime.now(UTC).replace(microsecond=0)
    await get_client().insert(
        "loom.documents",
        [
            {
                "org": org,
                "namespace": ns,
                "source_uri": uri,
                "doc_id": str(uuid.uuid4()),
                "content": f"page {uri}",
                "title": uri,
                "metadata": "{}",
                "content_sha256": hashlib.sha256(uri.encode()).hexdigest(),
                "tags": [f"source:{name}"],
                "version": 1,
                "revision": 0,
                "superseded_at": None,
                "ingested_at": now,
                "actor": "process:source-sync",
                "user_id": "-",
            }
            for uri in uris
        ],
    )


async def _world(ch_client: Any) -> dict[str, str]:
    """An org with two namespaces each registering the same workspace as `wiki`, a third
    the admin holds no grant on registering it too, the reader granted on the retiring
    namespace alone, and their copies: `u1` in both, `v1` in the retiring one alone."""
    from server.core.ch import get_client

    tag = uuid.uuid4().hex[:6]
    w = {
        "org": unique_org("consolidate"),
        "keep": f"cs-keep-{tag}",
        "team": f"cs-team-{tag}",
        "secret": f"cs-secret-{tag}",
    }
    seed_namespaces(
        ch_client,
        [
            {
                "org": w["org"],
                "namespace": w[ns],
                "owner_email": "ops@example.com",
                "classification": "restricted" if ns == "secret" else "standard",
            }
            for ns in ("keep", "team", "secret")
        ],
    )
    await grant_rows(
        get_client(),
        [
            {
                "org": w["org"],
                "namespace": w["team"],
                "subject": READER,
                "role": "viewer",
                "granted_by": "ops@example.com",
                "version": 1,
            }
        ],
    )
    for ns in ("keep", "team", "secret"):
        w[f"{ns}_id"] = _source(ch_client, w["org"], w[ns], "wiki")
    await _documents(w["org"], w["keep"], "wiki", ["notion://u1"])
    await _documents(w["org"], w["team"], "wiki", ["notion://u1", "notion://v1"])
    return w


def _body(w: dict[str, str], **over: Any) -> dict[str, Any]:
    return {
        "org": w["org"],
        "survivor": {"namespace": w["keep"], "name": "wiki"},
        "retiring": [{"namespace": w["team"], "name": "wiki"}],
        **over,
    }


async def test_a_duplicate_consolidates_after_its_dry_run(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    w = await _world(ch_client)
    org = w["org"]
    # A person's dashboard session: only a person confirms.
    admin = mint_test_token(
        org=org,
        namespaces=["*"],
        roles=["org_admin"],
        subject=ADMIN,
        is_service_account=False,
        session_id=uuid.uuid4().hex,
        first_party=True,
        ttl_seconds=1800,
    )

    listed = await _post(served, LIST, admin, {"org": org, "rows": "duplicates"})
    assert listed.status_code == 200, listed.text[:400]
    rows = {(r["namespace"], r["name"]): r for r in listed.json()["duplicates"]}
    assert set(rows) == {(w["keep"], "wiki"), (w["team"], "wiki")}
    assert rows[(w["keep"], "wiki")]["others"] == [{"namespace": w["team"], "name": "wiki"}]
    assert rows[(w["keep"], "wiki")]["hidden"] == 1  # the restricted namespace's

    dry = await _post(served, OP, admin, _body(w))
    assert dry.status_code == 200, dry.text[:400]
    preview = dry.json()
    [retiring] = preview["retiring"]
    assert (retiring["items"], retiring["shared"], retiring["only_here"]) == (2, 1, 1)
    assert retiring["only_here_named"] == ["notion://v1"] and retiring["outcome"] == "retire"
    assert preview["losing_reach"] == [READER]
    assert [(o["namespace"], o["subject"]) for o in preview["offers"]] == [(w["keep"], READER)]

    refused = await _post(served, OP, admin, _body(w, dry_run=False))
    assert refused.status_code == 409, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "preview_required"

    sent = _body(w, dry_run=False, preview_sha256=preview["preview_sha256"])
    confirmed = await _post(served, OP, admin, sent)
    assert confirmed.status_code == 200, confirmed.text[:400]
    assert [r["done"] for r in confirmed.json()["retiring"]] == [True]
    again = await _post(served, OP, admin, sent)
    assert again.status_code == 200, again.text[:400]
    assert [r["done"] for r in again.json()["retiring"]] == [True]
    after = await _post(served, LIST, admin, {"org": org, "rows": "duplicates"})
    assert (w["team"], "wiki") not in {
        (r["namespace"], r["name"]) for r in after.json()["duplicates"]
    }


async def test_knowledge_source_consolidate_out_of_reach_answers_as_missing(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    """An org admin of another org is refused at the gate, naming none of this org's
    namespaces. An org admin of this org who holds no grant on the restricted namespace is
    answered for its registration as for a name no namespace holds."""
    w = await _world(ch_client)
    org = w["org"]
    foreign = mint_test_token(
        org=unique_org("consolidate-foreign"), namespaces=["*"], roles=["org_admin"]
    )
    refused = await _post(served, OP, foreign, _body(w))
    assert refused.status_code == 403, refused.text[:400]
    assert w["keep"] not in refused.text and w["secret"] not in refused.text

    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"], subject=ADMIN)
    hidden = await _post(
        served, OP, admin, _body(w, retiring=[{"namespace": w["secret"], "name": "wiki"}])
    )
    missing = await _post(
        served, OP, admin, _body(w, retiring=[{"namespace": w["secret"], "name": "nothing"}])
    )
    assert hidden.status_code == missing.status_code == 404, hidden.text[:400]
    assert hidden.json()["detail"]["code"] == missing.json()["detail"]["code"] == "SOURCE_NOT_FOUND"
