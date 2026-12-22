"""A live source registered on the test's own ClickHouse, served by the server in this
process (`_in_process.served`), and the Python SDK and the `loom` CLI pointed at it; and a
synced page a fresh read re-reads from its source.

`registered` adds a live source over the run's error events, stores its spec and approves
it through a client that carries a namespace admin's person token (`as_admin`), so its
operations serve: by default the parity source `team/parity`, whose one operation
`count_by_service` takes two typed parameters (`tests/fixtures/live/spec_parity.json`).
The SDK and the CLI reach the app through `_cli_in_process.answer_here`, each in a thread
of its own, since each request it sends is answered on the test's loop.

`fresh_item` serves the application with a namespace whose page source holds one page,
and the source's synced copy of it."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from tests.integration import _in_process
from tests.integration._live_targets import LiveTargets, host

ROOT = Path(__file__).resolve().parents[2]
SPECS = ROOT / "tests" / "fixtures" / "live"
# The subject of the person token that registers and approves a live source.
ADMIN = "admin"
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
# The headers of the app's answer that describe its body as sent, which is passed on
# decoded and whole.
_SENT_AS = frozenset({"content-encoding", "content-length", "transfer-encoding"})


@pytest_asyncio.fixture
async def live_app(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The server in this process, with the test ClickHouse's host listed for live
    sources."""
    async with _in_process.served(monkeypatch, live_hosts=host()) as client:
        yield client


def as_admin(
    client: httpx.AsyncClient, mint: Callable[..., str], org: str, namespace: str = NAMESPACE
) -> str:
    """Make `client` carry the person token of `ADMIN`, an admin and writer of
    `namespace`, as `registered` needs; the token. A request that sends a token of its own
    is still made as that token's caller."""
    bearer = mint(
        org=org,
        namespaces=[namespace],
        roles=["admin", "writer"],
        subject=ADMIN,
        is_service_account=False,
    )
    client.headers["Authorization"] = f"Bearer {bearer}"
    return bearer


def _errors(targets: LiveTargets) -> None:
    """The run database's error events, `_ERRORS`."""
    db = targets.database
    targets.ch.command(
        f"CREATE TABLE {db}.errors (id UInt64, ts DateTime64(3, 'UTC'), service String, "
        "level String, message String) ENGINE = MergeTree ORDER BY (service, ts)"
    )
    rows = ", ".join(
        f"({i}, '{ts}', '{service}', '{level}', '{message}')"
        for i, ts, service, level, message in _ERRORS
    )
    targets.ch.command(f"INSERT INTO {db}.errors (id, ts, service, level, message) VALUES {rows}")


def spec_file(targets: LiveTargets, name: str = "spec_parity.json") -> dict[str, Any]:
    """The spec fixture `name`, its cards keyed by the run database's tables."""
    raw: dict[str, Any] = json.loads((SPECS / name).read_text(encoding="utf-8"))
    raw["cards"] = {
        f"{targets.database}.{key.split('.', 1)[1]}": card for key, card in raw["cards"].items()
    }
    return raw


async def registered(
    client: httpx.AsyncClient,
    org: str,
    namespace: str,
    *,
    name: str,
    spec: str | dict[str, Any],
    targets: LiveTargets,
) -> dict[str, Any]:
    """A live source `name` of `namespace` over the run's error events: added, its spec
    stored and approved through `client`, which carries a namespace admin's person token
    (`as_admin`), then waits for the card run the approval started. `spec` names a spec
    file of `tests/fixtures/live`, or is the spec itself. The admin's `live.source.list`
    row of the source."""
    from server.core import background

    _errors(targets)
    user = targets.user(
        f"live_{name}".replace("-", "_"), grants=["GRANT SELECT ON {db}.errors TO {user}"]
    )
    where = {"org": org, "namespace": namespace, "name": name}

    async def sent(op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await client.post(f"/v1/{op}", json=body, timeout=60.0)
        assert r.status_code == 200, f"{op}: {r.text[:800]}"
        answer: dict[str, Any] = r.json()
        return answer

    raw = spec_file(targets, spec) if isinstance(spec, str) else spec
    objects = [*user["objects"], f"{targets.database}.errors"]
    await sent("live.source.add", {**where, **user, "objects": objects})
    stored = await sent("live.source.set_spec", {**where, "spec": raw})
    approved = await sent("live.source.approve", {**where, "digest": stored["digest"]})
    assert approved["check_state"] == "ready", approved
    assert await background.drain_task_sets(timeout_s=30)
    listed = await sent("live.source.list", {"org": org, "namespace": namespace})
    [row] = [r for r in listed["sources"] if r["name"] == name]
    return dict(row)


def answered_here(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bearer: str
) -> None:
    """Point the SDK and the CLI at `client` with `bearer` as their key."""
    from tests.integration._cli_in_process import answer_here

    async def answer(request: httpx.Request) -> httpx.Response:
        r = await client.request(
            request.method, request.url.path, content=request.content, headers=request.headers
        )
        headers = [(k, v) for k, v in r.headers.multi_items() if k.lower() not in _SENT_AS]
        return httpx.Response(r.status_code, content=r.content, headers=headers)

    answer_here(answer, monkeypatch, tmp_path, token=bearer)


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
    from server.knowledge.app import source_probes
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
    token = mint(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    headers = {"Authorization": f"Bearer {token}"}
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30
        ) as client:
            for op, body in (
                ("namespace.register", {"owner_email": "owner@example.com"}),
                (
                    "knowledge.source.add",
                    {
                        "name": "pages",
                        "kind": "notion",
                        "items": [{"type": "page", "id": page_id}],
                        "credential": CREDENTIAL,
                    },
                ),
            ):
                response = await client.post(
                    f"/v1/{op}", headers=headers, json={"org": org, "namespace": ns, **body}
                )
                assert response.status_code == 200, response.text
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
