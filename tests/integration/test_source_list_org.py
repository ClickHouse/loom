# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""`knowledge.source.list_org` on the test's own ClickHouse, through the real HTTP transport
in this process on a server that requires a token: an org admin's pages over two namespaces
in (namespace, name) order; a restricted namespace listed only to an org admin its gate
admits (a claim naming it and a grant on it), with a rate to its admin alone, and a mirror's
sources never; a cursor read back for another org or the other table refused; a namespace
admin and a platform admin refused; a standing registration's live leg out of the caller's
scope left out; the first page's totals and the state and kind filters within the same
scope; a kind filter matching each row by the kind it shows; a backfill whose documents
done, estimate and write rate read alike on the namespace's list, the org-wide list and
`loom knowledge source list --progress` given the list's answer, the org-wide list refused
to a namespace admin; and a registration whose breaker three failing `live.query` calls
opened in this process, listed open with its outcomes by another server process on the
same stores."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import os
import re
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio

from server.core import instances
from tests.integration import _in_process
from tests.integration._live_targets import live_targets  # noqa: F401 — fixture reuse
from tests.integration._resources import grant_rows, seed_namespaces, unique_org
from tests.integration._sources import CONFIG, put_source
from tests.unit._fleet import lowest_live

OP = "/v1/knowledge.source.list_org"
# A mirror's name: no token is admitted to it and no org-wide read shows it.
MIRROR = "acl-" + "0f" * 12
GRANTED = "granted@example.com"
# Holds a viewer grant on the restricted namespace: the org-wide scope admits it there.
VIEWED = "viewed@example.com"
# A window the fixture spec's operation accepts.
_WINDOW = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T12:00:00Z"}
# How long the audit rows the broker writes in the background may take to be read.
_LANDED_S = 25.0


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

    lowest_live(monkeypatch, instances.schema_version())  # this process sends no heartbeat
    async with _in_process.stores():
        await revocation.refresh()
        app = HTTPApplication()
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
    """An org with two open namespaces, a restricted one `GRANTED` administers and `VIEWED`
    views, and a mirror, each holding sources, each source's id under its name; before any
    request names the org, so no cache holds it."""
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
                "subject": subject,
                "role": role,
                "granted_by": "ops@example.com",
                "version": 1,
            }
            for subject, role in ((GRANTED, "admin"), (VIEWED, "viewer"))
        ],
    )
    for ns, name in (("a", "beta"), ("a", "alpha"), ("b", "gamma"), ("restricted", "secret")):
        w[name] = _source(ch_client, w["org"], w[ns], name)
    w["mirrored"] = _source(ch_client, w["org"], MIRROR, "mirrored")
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


async def test_a_restricted_namespace_s_viewer_reads_no_retry_and_no_rate(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    """An org admin who only views the restricted namespace lists its source, with no retry
    and no rate: a budget shows to the namespace's admins alone. Its admin reads both."""
    w = await _world(ch_client)
    org = w["org"]

    async def restricted_row(subject: str) -> dict[str, Any]:
        bearer = mint_test_token(
            org=org, namespaces=[w["restricted"]], roles=["org_admin"], subject=subject
        )
        r = await _list(served, bearer, {"org": org})
        assert r.status_code == 200, r.text[:400]
        [row] = [x for x in r.json()["sources"] if x["namespace"] == w["restricted"]]
        return row

    viewed = await restricted_row(VIEWED)
    assert (viewed["name"], viewed["can_retry"], viewed["rate"]) == ("secret", False, None)
    administered = await restricted_row(GRANTED)
    assert administered["can_retry"] is True and administered["rate"] is not None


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


async def test_the_totals_and_the_filters_stay_within_the_caller_s_scope(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    """The first page's totals count every page of the caller's scope, whatever the filters,
    with the failing sources among them: the restricted namespace's only for an org admin
    its gate admits, and a mirror's never. A state filter lists only the rows judged in that
    state, a kind filter only the rows of that kind, and a cursor reads back only under the
    filters it was read with, in any order."""
    from server.knowledge.store import sources as store

    w = await _world(ch_client)
    org = w["org"]
    failed = {"status": "failed", "last_synced_at": "2026-01-01T00:00:00+00:00"}
    for ns, name in (("a", "alpha"), ("restricted", "secret"), (MIRROR, "mirrored")):
        namespace = w.get(ns, ns)
        await store.write_state(
            org, namespace, name, source_id=w[name], state_value="", detail=failed
        )
    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="oa@example.com"
    )

    first = await _list(served, admin, {"org": org})
    assert first.status_code == 200, first.text[:400]
    assert first.json()["totals"] == {"sources": 3, "failing": 1}
    failing = await _list(served, admin, {"org": org, "states": ["not_syncing"]})
    assert failing.status_code == 200, failing.text[:400]
    assert _names(failing.json()) == [(w["a"], "alpha")]
    assert failing.json()["totals"] == {"sources": 3, "failing": 1}
    unread = await _list(served, admin, {"org": org, "states": ["unknown"]})
    assert _names(unread.json()) == [(w["a"], "beta"), (w["b"], "gamma")]
    none = await _list(served, admin, {"org": org, "kinds": ["slack"]})
    assert none.status_code == 200, none.text[:400]
    assert none.json()["sources"] == [] and none.json()["next"] is None
    assert none.json()["totals"] == {"sources": 3, "failing": 1}

    states = ["unknown", "not_syncing"]
    paged = await _list(served, admin, {"org": org, "states": states, "page_size": 1})
    assert paged.status_code == 200, paged.text[:400]
    assert _names(paged.json()) == [(w["a"], "alpha")]
    after = paged.json()["next"]["arguments"]
    assert after["states"] == states
    assert paged.json()["totals"] == {"sources": 3, "failing": 1}
    unfiltered = await _list(served, admin, {"org": org, "cursor": after["cursor"]})
    assert unfiltered.status_code == 422, unfiltered.text[:400]
    reordered = {**after, "states": list(reversed(states))}
    second = await _list(served, admin, reordered)
    assert second.status_code == 200, second.text[:400]
    assert _names(second.json()) == [(w["a"], "beta")] and second.json()["totals"] is None
    for answer in (first, failing, unread, none, paged, second):
        assert w["restricted"] not in answer.text and MIRROR not in answer.text

    granted = mint_test_token(
        org=org, namespaces=[w["restricted"]], roles=["org_admin"], subject=GRANTED
    )
    whole = await _list(served, granted, {"org": org, "states": ["not_syncing"]})
    assert whole.status_code == 200, whole.text[:400]
    assert _names(whole.json()) == [(w["a"], "alpha"), (w["restricted"], "secret")]
    assert whole.json()["totals"] == {"sources": 4, "failing": 2}


async def test_the_kind_filter_lists_the_rows_by_the_kind_they_show(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    """A kind filter lists the rows that show one of its kinds: a native source by the kind
    its row holds, and a source a worker syncs as `mcp` alone, though its kind column says
    `gdrive`."""
    w = await _world(ch_client)
    org = w["org"]
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": w["b"],
            "name": "worker",
            "source_id": str(uuid.uuid4()),
            "kind": "gdrive",
            "credential_mode": "worker",
            "created_by": "ana@example.com",
            "active": True,
        },
    )
    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="oa@example.com"
    )

    async def kinds(*wanted: str) -> list[tuple[str, str, str]]:
        r = await _list(served, admin, {"org": org, "kinds": list(wanted)})
        assert r.status_code == 200, r.text[:400]
        return [(row["namespace"], row["name"], row["kind"]) for row in r.json()["sources"]]

    native = [(w["a"], "alpha", "gdrive"), (w["a"], "beta", "gdrive"), (w["b"], "gamma", "gdrive")]
    assert await kinds("gdrive") == native
    assert await kinds("mcp") == [(w["b"], "worker", "mcp")]
    assert await kinds("mcp", "gdrive") == [*native, (w["b"], "worker", "mcp")]


async def test_a_namespace_admin_and_a_platform_admin_are_refused_and_an_org_admin_listed(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    w = await _world(ch_client)
    org = w["org"]
    ns_admin = mint_test_token(
        org=org, namespaces=[w["a"]], roles=["admin"], subject="na@example.com"
    )
    platform = mint_test_token(org=org, namespaces=["*"], roles=["platform_admin"])
    for token in (ns_admin, platform):
        refused = await _list(served, token, {"org": org})
        assert refused.status_code == 403, refused.text[:400]
        assert "alpha" not in refused.text

    org_admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"])
    listed = await _list(served, org_admin, {"org": org})
    assert listed.status_code == 200, listed.text[:400]
    assert (w["a"], "alpha") in _names(listed.json())
    assert MIRROR not in listed.text


async def test_a_backfill_reads_alike_on_both_lists_and_the_cli(
    served: Any,
    ch_client: Any,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """During a backfill, the source's namespace list and the org-wide list as an org admin
    answer the same documents done, estimate and write rate, and no complete listing yet;
    `loom knowledge source list --progress`, given the namespace list's answer, sends that
    list's request and prints the same figures. A namespace admin who is no org admin is
    refused the org-wide list and reads the same figures from the namespace's list."""
    from server.cli import knowledge_source as cli
    from server.knowledge.domain import source_passes as passes
    from server.knowledge.store import source_passes as passes_store
    from server.knowledge.store import sources as store

    w = await _world(ch_client)
    org, ns = w["org"], w["a"]
    now = datetime.now(UTC).replace(microsecond=0)
    started = now - timedelta(minutes=50)
    listing = passes.ListingProgress(started.isoformat(), "", None, 4_000, 120_000)
    detail = {"status": "ok", "last_synced_at": now.isoformat(), passes.LISTING: listing.stored()}
    await store.write_state(org, ns, "alpha", source_id=w["alpha"], state_value="", detail=detail)
    # The backfill's pass so far: a partial one, which the write rate counts.
    await passes_store.insert(
        [
            passes.PassRecord(
                org=org,
                namespace=ns,
                source_id=w["alpha"],
                home_namespace=ns,
                source_name="alpha",
                pass_id=uuid.uuid4().hex,
                actor="worker:knowledge-source-sync",
                engine="native",
                trigger="schedule",
                full=True,
                complete=False,
                status="partial",
                started_at=started,
                ended_at=now - timedelta(minutes=5),
                listed=4_000,
                written=1_210,
            )
        ]
    )

    def figures(progress: dict[str, Any]) -> tuple[Any, ...]:
        return (
            progress["documents_done"],
            progress["documents_total_estimate"],
            progress["rate_per_hour"],
        )

    async def listed(bearer: str) -> tuple[dict[str, Any], dict[str, Any]]:
        r = await served.post(
            "/v1/knowledge.source.list",
            json={"org": org, "namespace": ns},
            headers={"Authorization": f"Bearer {bearer}"},
            timeout=60.0,
        )
        assert r.status_code == 200, r.text[:400]
        [entry] = [s for s in r.json()["sources"] if s["name"] == "alpha"]
        return r.json(), entry

    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="oa@example.com"
    )
    answer, entry = await listed(admin)
    org_wide = await _list(served, admin, {"org": org})
    assert org_wide.status_code == 200, org_wide.text[:400]
    [row] = [r for r in org_wide.json()["sources"] if r["name"] == "alpha"]
    assert figures(row["progress"]) == figures(entry["progress"]) == (4_000, 120_000, 1_210)
    assert row["progress"]["listing_ended_at"] == entry["progress"]["listing_ended_at"] == ""
    assert row["first_full_at"] == entry["sync"]["first_full_at"] == ""
    assert row["last_good_pass"] == entry["last_good_pass"] == []

    # The CLI words the list's answer: the same refresh, read once. The served app runs
    # in-process with no listening port, so the CLI is handed the answer the list gave.
    sent: list[tuple[str, dict[str, Any]]] = []

    def post_op(url: str, op: str, body: dict[str, Any], token: str) -> tuple[int, Any]:
        sent.append((op, body))
        return 200, answer

    monkeypatch.setattr(cli, "connect", lambda args: (admin, "flag"))
    monkeypatch.setattr(cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(cli, "post_op", post_op)
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    argv = ["source", "list", "--namespace", ns, "--org", org, "--progress"]
    args = parser.parse_args([*argv, "--server-url", "http://test", "--token", admin])
    assert args.func(args) == 0
    assert sent == [("knowledge.source.list", {"org": org, "namespace": ns})]
    [printed] = [
        re.split(r"\s{2,}", line)
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("alpha ")
    ]
    assert printed[2:6] == ["—", "—", "4,000 of ~120,000 documents so far", "1,210"]

    ns_admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="na@example.com")
    refused = await _list(served, ns_admin, {"org": org})
    assert refused.status_code == 403, refused.text[:400]
    assert "alpha" not in refused.text
    _, own = await listed(ns_admin)
    assert figures(own["progress"]) == figures(row["progress"])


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


async def test_a_live_leg_out_of_the_scope_is_not_listed(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    """The live page keeps the leg states whose namespace the caller's scope admits: a leg
    in an open namespace is listed with its outcome, one in the restricted namespace the
    token holds no grant on is not. Both legs' registrations stand, so the scope alone
    leaves the restricted one out."""
    w = await _world(ch_client)
    org = w["org"]

    def leg(ns: str, name: str) -> list[Any]:
        """A registration of `name` in `ns` and the audit row of one leg it ran."""
        source_id = str(uuid.uuid4())
        ch_client.insert(
            "loom.live_sources",
            [[org, w[ns], name, 1, source_id, "clickhouse", "service"]],
            column_names=[
                "org",
                "namespace",
                "source_name",
                "version",
                "source_id",
                "engine",
                "credential_mode",
            ],
        )
        who = {"source_id": source_id, "source_name": name, "engine": "clickhouse"}
        subject = json.dumps({**who, "state": "searched", "reason": ""})
        return ["live.leg", org, w[ns], "sa:reader", subject, "req-live"]

    ch_client.insert(
        "loom.audit_log",
        [leg("a", "warehouse"), leg("restricted", "vault")],
        column_names=["event_type", "org", "namespace", "actor", "subject", "request_id"],
    )
    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="oa@example.com"
    )
    r = await _list(served, admin, {"org": org, "rows": "live"})
    assert r.status_code == 200, r.text[:400]
    [row] = r.json()["live"]
    assert (row["namespace"], row["name"], row["breaker"]) == (w["a"], "warehouse", "closed")
    assert row["outcomes_24h"] == {"searched": 1}
    assert "vault" not in r.text and w["restricted"] not in r.text


@pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user")
async def test_an_open_breaker_shows_with_its_likeliest_failure(
    served: Any,
    live_targets: Any,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three `live.query` calls whose upstream fails open the registration's breaker in
    this process, and the fourth is refused `breaker_open` before it calls; another server
    process on the same stores, which ran no leg, then lists the registration with its
    breaker open, when it opened and every outcome of its legs, from the broker's own
    audit rows."""
    import httpx

    from server.core import instances
    from server.core.ch import get_client
    from server.live.app import engines
    from server.settings import settings
    from tests.fixtures.live.engine import Fail, ScriptedEngine
    from tests.integration._live_targets import host, post, token
    from tests.integration._spawn import loom_server
    from tests.integration.test_live_registration_ready import _approved, _registered, _spec

    monkeypatch.setattr(settings, "live_private_hosts", host())
    monkeypatch.setattr(settings, "live_breaker_failures", 3)
    org, admin, _ = await _registered(served, mint_test_token, live_targets, "readonly_one")
    _, approved = await _approved(served, admin, org, _spec(live_targets))
    assert approved.status_code == 200, approved.text[:800]
    assert approved.json()["check_state"] == "ready"
    # The approved operation's runner fails upstream on every call, after the golden check.
    engine = ScriptedEngine()
    engine.script("c0", Fail())
    adapter = dataclasses.replace(engines.ENGINES["clickhouse"], runner=engine)
    monkeypatch.setitem(engines.ENGINES, "clickhouse", adapter)
    viewer = token(mint_test_token, org, "analytics", "viewer")
    call = {"op": "analytics/events/errors_by_service", "params": _WINDOW}
    answered = []
    for _ in range(4):
        r = await post(served, viewer, "live.query", {"org": org, "calls": [call]})
        assert r.status_code == 200, r.text[:800]
        [one] = r.json()["calls"]
        answered.append((one["status"], one["reason"]))
    assert answered == [("unavailable", "upstream_error")] * 3 + [("unavailable", "breaker_open")]
    assert engine.calls["c0"] == 3

    org_admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="oa@example.com"
    )
    env = {
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_IDENTITY_PROVIDER": "",
        "LOOM_BACKGROUND_WORKERS": "off",
        "LOOM_INSTANCE_LABEL": "it:list-org-breaker",
    }
    # This process holds the breaker: its heartbeat makes it a live process to the other
    # one, and serving no traffic it counts in no replica's rate-limit share.
    monkeypatch.setattr(settings, "serves_traffic", False)
    try:
        with loom_server("list-org-breaker", env) as second:
            async with httpx.AsyncClient(base_url=second, timeout=60.0, trust_env=False) as other:
                page = await _open_breaker_listed(other, org_admin, org, instances, get_client)
    finally:
        await instances.beat(get_client(), stopped=True)
    [row] = page["live"]
    assert (row["namespace"], row["name"], row["engine"]) == ("analytics", "events", "clickhouse")
    assert row["breaker"] == "open" and row["opened_at"]
    assert row["outcomes_24h"] == {"unavailable:upstream_error": 3, "unavailable:breaker_open": 1}
    assert row["org_cap"] > 0 and "in_flight" not in row


async def _open_breaker_listed(
    client: Any, bearer: str, org: str, instances: Any, get_client: Any
) -> dict[str, Any]:
    """The other process's live page once the breaker's and the legs' audit rows, written
    in the background, have landed, beating for this process meanwhile."""
    deadline = time.monotonic() + _LANDED_S
    while True:
        await instances.beat(get_client())
        r = await _list(client, bearer, {"org": org, "rows": "live"})
        assert r.status_code == 200, r.text[:400]
        page: dict[str, Any] = r.json()
        rows = page["live"]
        if rows and rows[0]["breaker"] == "open" and sum(rows[0]["outcomes_24h"].values()) == 4:
            return page
        assert time.monotonic() < deadline, page
        await asyncio.sleep(0.5)
