"""A live source registered on the test's own ClickHouse, served by the server in this
process (`_in_process.served`), and the Python SDK and the `loom` CLI pointed at it; and a
synced page a fresh read re-reads from its source.

`registered` adds a live source over the run's error events, stores its spec and approves
it with a namespace admin's person token (`admin_token`), so its operations serve; the
tests register the parity source `team/parity` (`name=NAME, spec="spec_parity.json"`),
whose one operation `count_by_service` takes two typed parameters. With
`engine="mapped"` it registers the operations of a mapped spec on a source worker in this
process (`tests/fixtures/live/companion.py`) instead, enrolling the people whose own
accounts its operations read (`enrolled`). The SDK and the CLI
reach the app through `_cli_in_process.answer_here` and `served_by`, each in a thread of
its own (`in_thread`), since each request it sends is answered on the test's loop.

`fresh_item` serves the application with a namespace whose page source holds one page,
and the source's synced copy of it."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._live_targets import LiveTargets, host
from tests.integration._resources import past_rate_limit

if TYPE_CHECKING:
    from tests.fixtures.live.companion import Companion

ROOT = Path(__file__).resolve().parents[2]
SPECS = ROOT / "tests" / "fixtures" / "live"
# The subject of the person token that registers and approves a live source.
ADMIN = "admin"
# The subject of the admin `fresh_item` mints, the owner of the namespace it registers.
PAGES_ADMIN = "pages-admin"
NAMESPACE, NAME, OPERATION = "team", "parity", "count_by_service"
SINCE = "2026-01-01T00:00:00Z"
# The parity operation's parameters, which answer one row: the seeded `api` errors.
PARAMS = {"service": "api", "since": SINCE}
API_ERRORS = 3
_ERRORS = [
    *((i, "2026-03-01 10:00:00", "api", "error", f"timeout {i}") for i in range(1, 4)),
    (4, "2026-03-01 11:00:00", "web", "error", "bad gateway"),
    (5, "2025-12-01 09:00:00", "api", "error", "before the window"),
]
# The page `fresh_item` serves: its source's credential, the text its copy holds and the
# revision that text was synced at.
CREDENTIAL = "read-only-source-credential"
STORED = "The plan: the east wing opens on Monday, the west wing on Friday.\n" * 3
STORED_REVISION = "2026-02-01T09:00:00.000Z"


@pytest_asyncio.fixture
async def live_app(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The server in this process, with the test ClickHouse's host listed for live
    sources."""
    async with _in_process.served(monkeypatch, live_hosts=host()) as client:
        yield client


def admin_token(
    mint: Callable[..., str], org: str, namespace: str = NAMESPACE, *, session: bool = False
) -> str:
    """The person token of `ADMIN`, an admin and writer of `namespace`, which `registered`
    sends; with `session`, `ADMIN`'s own sign-in session, whose account the golden call
    of a mapped operation that reads as a person runs with."""
    return mint(
        org=org,
        namespaces=[namespace],
        roles=["admin", "writer"],
        subject=ADMIN,
        is_service_account=False,
        session_id=str(uuid.uuid4()) if session else None,
    )


def _errors(targets: LiveTargets) -> str:
    """The run database's table of error events, `_ERRORS`: made and filled at the first
    call for `targets`, then read as it is, so every source of the run reads the same
    rows."""
    table = f"{targets.database}.errors"
    if int(targets.ch.command(f"EXISTS TABLE {table}")):
        return table
    targets.ch.command(
        f"CREATE TABLE {table} (id UInt64, ts DateTime64(3, 'UTC'), service String, "
        "level String, message String) ENGINE = MergeTree ORDER BY (service, ts)"
    )
    rows = ", ".join(
        f"({i}, '{ts}', '{service}', '{level}', '{message}')"
        for i, ts, service, level, message in _ERRORS
    )
    targets.ch.command(f"INSERT INTO {table} (id, ts, service, level, message) VALUES {rows}")
    return table


def spec_file(targets: LiveTargets, name: str = "spec_parity.json") -> dict[str, Any]:
    """The spec fixture `name`, its cards keyed by the run database's tables."""
    raw: dict[str, Any] = json.loads((SPECS / name).read_text(encoding="utf-8"))
    raw["cards"] = {
        f"{targets.database}.{key.split('.', 1)[1]}": card for key, card in raw["cards"].items()
    }
    return raw


async def registered(
    client: httpx.AsyncClient,
    bearer: str,
    org: str,
    namespace: str,
    *,
    name: str,
    spec: str | dict[str, Any],
    targets: LiveTargets | None = None,
    engine: Literal["clickhouse", "mapped"] = "clickhouse",
    companion: Companion | None = None,
    accounts: Sequence[str] = (),
    **add: Any,
) -> dict[str, Any]:
    """A live source `name` of `namespace`: added with the fields `add` holds besides its
    own, its spec stored and approved through `client` with `bearer`, a namespace admin's
    person token (`admin_token`), then waits for the card run the approval started in
    this process. `spec` names a spec file of `tests/fixtures/live`, or is the spec
    itself. The admin's `live.source.list` row of the source.

    A ClickHouse source reads the run's error events on `targets`. A mapped source runs on
    `companion`: its operations are mounted as a live profile for `org`, each tool call
    pinned to the tool as `companion.tools` lists it (`Companion.mount_ops`), and the source
    names the profile and the org's account profile. Each person in `accounts` is
    enrolled, and `ADMIN` too when an operation reads as a person, since its golden call
    runs with the approving admin's own account: `bearer` is then `ADMIN`'s own sign-in
    session (`admin_token(..., session=True)`)."""
    from server.core import background

    where = {"org": org, "namespace": namespace, "name": name}
    headers = {"Authorization": f"Bearer {bearer}"}

    async def sent(op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await past_rate_limit(
            lambda: client.post(f"/v1/{op}", json=body, headers=headers, timeout=60.0)
        )
        assert r.status_code == 200, f"{op}: {r.text[:800]}"
        answer: dict[str, Any] = r.json()
        return answer

    if engine == "mapped":
        assert companion is not None, "a mapped source runs on a source worker"
        raw = _spec_json(spec)
        live_ops, fields = await _mapped(companion, org, namespace, raw["live_ops"], accounts)
        raw = {**raw, "live_ops": live_ops}
    else:
        assert targets is not None, "a ClickHouse source reads the run's error events"
        raw = spec_file(targets, spec) if isinstance(spec, str) else spec
        fields = _over_errors(targets, name)
    await sent("live.source.add", {**where, **fields, **add})
    stored = await sent("live.source.set_spec", {**where, "spec": raw})
    approved = await sent("live.source.approve", {**where, "digest": stored["digest"]})
    assert approved["check_state"] == "ready", approved
    assert await background.drain_task_sets(timeout_s=30)
    listed = await sent("live.source.list", {"org": org, "namespace": namespace})
    [row] = [r for r in listed["sources"] if r["name"] == name]
    return dict(row)


def _spec_json(spec: str | dict[str, Any]) -> dict[str, Any]:
    """The spec fixture `spec` names as it is written, or `spec` itself."""
    if not isinstance(spec, str):
        return spec
    raw: dict[str, Any] = json.loads((SPECS / spec).read_text(encoding="utf-8"))
    return raw


def _over_errors(targets: LiveTargets, name: str) -> dict[str, Any]:
    """The add fields of a ClickHouse source `name` over the run's error events: a login
    of its own that reads them."""
    errors = _errors(targets)
    user = targets.user(
        f"live_{name}".replace("-", "_"), grants=["GRANT SELECT ON {db}.errors TO {user}"]
    )
    return {**user, "objects": [*user["objects"], errors]}


async def _mapped(
    companion: Companion,
    org: str,
    namespace: str,
    live_ops: Sequence[Mapping[str, Any]],
    accounts: Sequence[str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """`live_ops` mounted on `companion` for `org`, as a spec sets them, and the add fields
    of a mapped source on them; each person of `accounts` enrolled, and `ADMIN` too when
    an operation reads as a person."""
    pinned, digest = companion.mount_ops(org, live_ops)
    person_ops = any(op.get("credential_mode") in ("connected", "obo") for op in pinned)
    for person in (*accounts, *((ADMIN,) if person_ops else ())):
        await enrolled(companion, org, namespace, person)
    fields = {
        "engine": "mapped",
        "worker_id": str(companion.worker_id),
        "profile_digest": digest,
        "account_profile_digest": companion.account_profile_digest(org),
    }
    return pinned, fields


async def enrolled(companion: Companion, org: str, namespace: str, person: str) -> str:
    """`person`'s active account on `org`'s account profile of `companion`, as an
    enrollment leaves it: the worker's record, holding a bearer token of the person's own
    (`companion.bearers`), and Loom's account row in `namespace`. A person enrolled before
    keeps their account. The bearer."""
    from server.core import pg

    if (bearer := companion.bearers.get(person)) is not None:
        return bearer
    bearer = f"bearer-{person}-{uuid.uuid4().hex[:12]}"
    connection = companion.account(org, person, bearer)
    await pg.execute(
        "INSERT INTO loom.mcp_worker_accounts (org, namespace, agent, subject, session_id,"
        " actor, source_class, worker_id, profile_digest, connection_id, generation, active)"
        " VALUES ($1, $2, '-', $3, '-', $4, 'asserted', $5, $6, $7, 1, true)",
        org,
        namespace,
        person,
        f"human:{person}",
        companion.worker_id,
        companion.account_profile_digest(org),
        connection,
    )
    return bearer


async def in_thread[T](call: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """`call()` on a loop of its own in a thread, as the SDK runs beside the app."""
    return await asyncio.to_thread(asyncio.run, call())


@asynccontextmanager
async def fresh_item(
    mint: Callable[..., str], monkeypatch: pytest.MonkeyPatch, org: str, ns: str
) -> AsyncIterator[tuple[httpx.AsyncClient, dict[str, str], str]]:
    """The application in this process with auth on, the namespace registered with a page
    source `pages` that holds one page, the source's synced copy of that page (`STORED`,
    at `STORED_REVISION`), and a client with an admin's headers; yields them with the
    copy's address. The test scripts the page source's reads."""
    from server.core import background
    from server.knowledge.app import collection_wide_ack, source_probes
    from server.knowledge.domain.exposure import Exposure
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, source_tag
    from server.main import app
    from server.settings import settings
    from tests.integration import _mirrored_copy

    page_id = str(uuid.uuid4())
    uri = f"https://notion.example.com/Plan-{page_id}"
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(
        source_probes, "probe", AsyncMock(return_value=source_probes.Probe(documents=0, items=[]))
    )
    claims = {"org": org, "namespaces": ["*"], "roles": ["org_admin", "admin", "writer"]}
    headers = {"Authorization": f"Bearer {mint(**claims, subject=PAGES_ADMIN)}"}
    # A person acknowledges who reads the collection: a source a service token adds is
    # withheld until one does.
    person = mint(**claims, subject=PAGES_ADMIN, is_service_account=False)
    as_person = {"Authorization": f"Bearer {person}"}
    shared = Exposure((), more_roots=0, other=0, counted=0, complete=True, roots_digest="")
    pages = {
        "name": "pages",
        "kind": "notion",
        "items": [{"type": "page", "id": page_id}],
        "credential": CREDENTIAL,
    }
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30
        ) as client:

            async def ok(op: str, body: dict[str, Any]) -> dict[str, Any]:
                response = await client.post(
                    f"/v1/{op}", headers=as_person, json={"org": org, "namespace": ns, **body}
                )
                assert response.status_code == 200, response.text
                return dict(response.json())

            await ok("namespace.register", {"owner_email": PAGES_ADMIN})
            with monkeypatch.context() as patched:
                # What the source shares, which its preview would ask its provider.
                patched.setattr(collection_wide_ack, "exposure_of", AsyncMock(return_value=shared))
                shown = await ok("knowledge.source.add", {**pages, "dry_run": True})
                ack = {"collection_wide_ack": shown["ack_hash"]}
                await ok("knowledge.source.add", {**pages, **ack})
            await _mirrored_copy.document(
                org,
                ns,
                uri,
                STORED,
                title="Plan",
                tags=(source_tag("pages"),),
                actor=SYNC_WORKER_ACTOR,
                metadata={
                    "source_kind": "notion",
                    "source_name": "pages",
                    "ingested_from": page_id,
                    "source_revision": STORED_REVISION,
                },
            )
            yield client, headers, uri
        assert await background.drain_task_sets(timeout_s=10)
