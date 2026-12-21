"""`knowledge.source.list_org` on the test's own ClickHouse, through the real HTTP transport in
this process on a server that requires a token: an org admin's pages over two namespaces in
(namespace, name) order; a restricted namespace listed only to an org admin its gate admits
(a claim naming it and a grant on it), and a mirror's sources never; a cursor read back for
another org or the other table refused; a namespace admin refused and a platform admin
listed; and a live registration whose breaker a live process opened, read from its
`live.leg` and `live.breaker` audit rows, with its likeliest failure among its outcomes."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._resources import grant_rows, seed_namespaces, unique_org
from tests.integration._sources import CONFIG, put_source

OP = "/v1/knowledge.source.list_org"
# A mirror's name: no token is admitted to it and no org-wide read shows it.
MIRROR = "acl-" + "0f" * 12
GRANTED = "granted@example.com"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The real operations, gates, handlers and request tail on a server that requires a
    token, in this process, beside this process's ClickHouse client."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import httpx
    from fastapi import FastAPI

    from server.auth import machines, revocation
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.transport import http as http_transport

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    async with _in_process.stores():
        await revocation.refresh()
        app = FastAPI()
        http_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    set_current_auth(None)


async def _list(client: Any, bearer: str, body: dict[str, Any]) -> Any:
    return await client.post(
        OP, json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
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
            "kind": "gdrive",
            "config_json": json.dumps(CONFIG),
            "credential_enc": "not-a-sealed-value",
            "created_by": "ana@example.com",
            "active": True,
        },
    )
    return source_id


async def _world(ch_client: Any) -> dict[str, str]:
    """An org with two open namespaces, a restricted one whose grant `GRANTED` holds, and a
    mirror, each holding sources; before any request names the org, so no cache holds it."""
    from server.core.ch import get_client

    tag = uuid.uuid4().hex[:6]
    w = {
        "org": unique_org("listorg"),
        "a": f"lo-a-{tag}",
        "b": f"lo-b-{tag}",
        "restricted": f"lo-r-{tag}",
    }
    seed_namespaces(
        ch_client,
        [
            {
                "org": w["org"],
                "namespace": w[ns],
                "owner_email": "ops@example.com",
                "classification": "restricted" if ns == "restricted" else "standard",
            }
            for ns in ("a", "b", "restricted")
        ],
    )
    await grant_rows(
        get_client(),
        [
            {
                "org": w["org"],
                "namespace": w["restricted"],
                "subject": GRANTED,
                "role": "admin",
                "granted_by": "ops@example.com",
                "version": 1,
            }
        ],
    )
    for ns, name in (("a", "beta"), ("a", "alpha"), ("b", "gamma"), ("restricted", "secret")):
        _source(ch_client, w["org"], w[ns], name)
    _source(ch_client, w["org"], MIRROR, "mirrored")
    return w


def _names(answer: dict[str, Any]) -> list[tuple[str, str]]:
    return [(row["namespace"], row["name"]) for row in answer["sources"]]


async def test_an_org_admin_pages_its_org_in_order_within_its_scope(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    w = await _world(ch_client)
    org = w["org"]
    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="oa@example.com"
    )

    first = await _list(served, admin, {"org": org, "page_size": 2})
    assert first.status_code == 200, first.text[:400]
    page = first.json()
    assert _names(page) == [(w["a"], "alpha"), (w["a"], "beta")]
    assert page["live"] == [] and page["next"]["op"] == "knowledge.source.list_org"
    row = page["sources"][0]
    assert (row["kind"], row["can_retry"]) == ("gdrive", True)
    assert row["state"] in ("current", "behind", "not_syncing", "paused", "unknown")
    second = await _list(served, admin, page["next"]["arguments"])
    assert second.status_code == 200, second.text[:400]
    assert _names(second.json()) == [(w["b"], "gamma")] and second.json()["next"] is None
    # Neither the restricted namespace this token's gate refuses nor the mirror.
    for answer in (first, second):
        assert w["restricted"] not in answer.text and MIRROR not in answer.text

    # An org admin whose claim names the restricted namespace and who holds a grant on it.
    granted = mint_test_token(
        org=org, namespaces=[w["restricted"]], roles=["org_admin"], subject=GRANTED
    )
    whole = await _list(served, granted, {"org": org})
    assert whole.status_code == 200, whole.text[:400]
    assert _names(whole.json()) == [
        (w["a"], "alpha"),
        (w["a"], "beta"),
        (w["b"], "gamma"),
        (w["restricted"], "secret"),
    ]
    assert MIRROR not in whole.text


async def test_a_cursor_reads_back_only_for_its_org_and_table(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    w = await _world(ch_client)
    org = w["org"]
    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="oa@example.com"
    )
    first = await _list(served, admin, {"org": org, "page_size": 1})
    cursor = first.json()["next"]["arguments"]["cursor"]

    live = await _list(served, admin, {"org": org, "rows": "live", "cursor": cursor})
    assert live.status_code == 422, live.text[:400]
    other = unique_org("listorg-other")
    theirs = mint_test_token(
        org=other, namespaces=["*"], roles=["org_admin"], subject="oa@example.com"
    )
    foreign = await _list(served, theirs, {"org": other, "cursor": cursor})
    assert foreign.status_code == 422, foreign.text[:400]
    assert w["a"] not in foreign.text


async def test_a_namespace_admin_is_refused_and_a_platform_admin_listed(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    w = await _world(ch_client)
    org = w["org"]
    ns_admin = mint_test_token(
        org=org, namespaces=[w["a"]], roles=["admin"], subject="na@example.com"
    )
    refused = await _list(served, ns_admin, {"org": org})
    assert refused.status_code == 403, refused.text[:400]
    assert "alpha" not in refused.text

    platform = mint_test_token(org=org, namespaces=["*"], roles=["platform_admin"])
    listed = await _list(served, platform, {"org": org})
    assert listed.status_code == 200, listed.text[:400]
    assert (w["a"], "alpha") in _names(listed.json())
    assert MIRROR not in listed.text


async def test_knowledge_source_list_org_out_of_reach_answers_as_missing(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    """An org admin of another org names this org: refused at the gate, naming none of its
    namespaces. An org admin of this org without a grant on its restricted namespace gets the
    same pages as when that namespace held no source."""
    w = await _world(ch_client)
    org = w["org"]
    foreign = mint_test_token(
        org=unique_org("listorg-foreign"), namespaces=["*"], roles=["org_admin"]
    )
    refused = await _list(served, foreign, {"org": org})
    assert refused.status_code == 403, refused.text[:400]
    assert w["a"] not in refused.text and w["restricted"] not in refused.text

    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="oa@example.com"
    )
    shown = await _list(served, admin, {"org": org})
    assert _names(shown.json()) == [(w["a"], "alpha"), (w["a"], "beta"), (w["b"], "gamma")]
    assert "secret" not in shown.text


async def test_an_open_breaker_shows_with_its_likeliest_failure(
    served: Any, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three failed legs and two the open breaker refused on a registration in an open
    namespace, its breaker opened by a live process, and a leg in the restricted namespace:
    the live page lists the first with its breaker open, when it opened and every outcome,
    and leaves the restricted one out."""
    from server.live.app import broker

    w = await _world(ch_client)
    org = w["org"]

    async def one_live_process(ch: Any, **_: Any) -> list[dict[str, Any]]:
        return [{"host": "web-a", "pid": 10}]

    monkeypatch.setattr(broker.instances, "read_live", one_live_process)
    warehouse = {"source_id": str(uuid.uuid4()), "source_name": "warehouse", "engine": "clickhouse"}
    hidden = {"source_id": str(uuid.uuid4()), "source_name": "vault", "engine": "clickhouse"}

    def leg(ns: str, who: dict[str, str], state: str, reason: str) -> list[Any]:
        subject = json.dumps({**who, "state": state, "reason": reason})
        return ["live.leg", org, w[ns], "sa:reader", subject, "req-live", ""]

    rows = [leg("a", warehouse, "unavailable", "upstream_error")] * 3
    rows += [leg("a", warehouse, "unavailable", "breaker_open")] * 2
    rows += [leg("restricted", hidden, "searched", "")]
    rows.append(
        [
            "live.breaker",
            org,
            w["a"],
            "sa:reader",
            json.dumps({**warehouse, "to": "open"}),
            "",
            "web-a:10",
        ]
    )
    ch_client.insert(
        "loom.audit_log",
        rows,
        column_names=[
            "event_type",
            "org",
            "namespace",
            "actor",
            "subject",
            "request_id",
            "instance",
        ],
    )
    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="oa@example.com"
    )
    r = await _list(served, admin, {"org": org, "rows": "live"})
    assert r.status_code == 200, r.text[:400]
    page = r.json()
    assert page["sources"] == [] and page["next"] is None
    [row] = page["live"]
    assert (row["namespace"], row["name"], row["engine"]) == (w["a"], "warehouse", "clickhouse")
    assert row["breaker"] == "open" and row["opened_at"]
    assert row["outcomes_24h"] == {"unavailable:upstream_error": 3, "unavailable:breaker_open": 2}
    assert row["org_cap"] > 0 and "in_flight" not in row
    assert "vault" not in r.text and w["restricted"] not in r.text
