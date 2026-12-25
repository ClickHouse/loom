"""The writer rules of a write's label against a real ClickHouse.

In this process, `label_for_write` (`server.memory.app.labels`) over the run records and
label state the store holds: a bot's token read that its run leaves out, a person's run
read where the target labels people's writes and refused while it lost reads, a write for
one person carrying that person's entry, a working namespace read in place of itself, and
a user erasure that leaves no label set or run read naming the person, in either form of
the entry, with no residue the census counts.

Through the ops, over HTTP and MCP in this process on a server that requires a token: a
bot's `memory.set` from a run that read for one person is stored in the target's derived
shadow as that person's row, and served to the person and to that bot reading for the
person alone, under the id bound and past it, where the label sets are read in a subquery;
`namespace.register` turns `label_person_writes` on over HTTP and is refused over MCP, and
a person's write there then carries what their run read, until the run lost reads. The ops
cases read the stored rows from ClickHouse, so they skip under the Postgres authority,
whose erasure of both entry forms `test_label_sets_pg.py` runs.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import machines, namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts
from server.core import ch, label_scope, pg
from server.core.datetimes import naive_utc_now
from server.core.errors import DerivationPendingError
from server.erasure.store import census, steps_labels, steps_ledgers
from server.erasure.store import mutations as erasure_mutations
from server.memory.app import labels, run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.domain.run_reads import ServedEntry
from server.memory.store import label_sets
from server.observability import run_context
from server.settings import settings
from tests.integration import _in_process
from tests.integration._resources import grant_rows, register_rows, unique_org

pytestmark = pytest.mark.asyncio

X = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
PERSON = principal_of(Claims("p1@example.com", token_id="jti-p", person="p1@example.com"))
P1 = principal_of(Claims("p1", token_id="jti-p1", person="p1"))
# Read as storing no content: a content write's per-item outcome has its own cases
# (`tests/unit/test_per_item_write.py`).
EXPERIMENTAL = SimpleNamespace(
    name="knowledge.upsert", maturity="experimental", ingest=False, stores_content=False
)


async def _no_machine(name: str, **_: Any) -> None:
    return None


async def _ready() -> bool:
    return True


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(machines, "get", _no_machine)
    monkeypatch.setattr(namespace_labels, "label_writes_ready", _ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", _ready)
    run_reads._families.clear()
    yield connected
    run_reads._families.clear()
    await connected.disconnect()


async def _read(org: str, key: str, p: Any, *names: str, audience: str = "") -> None:
    ident = run_reads.Ident(actor=p.subject)
    await run_reads.store.insert(
        [run_reads._row(org, key, "read", n, 0, audience, p, ident) for n in names]
    )


async def _label(org: str, p: Any, *, audience: str = "") -> Any:
    ctx = labels.WriteContext(org, "c", EXPERIMENTAL, None, p, audience)
    return await labels.label_for_write(ctx, labels.Declared())


async def test_a_token_read_the_run_leaves_out_is_named_apart(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("labels")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "x0")
    await run_reads.begin(org, "x0", X)
    await _read(org, "run:x0", X, "c")
    await _read(org, "tok:jti-x::", X, "r1")
    got = await _label(org, X)
    assert (got.entries, got.token_run_excluded) == ((), ("r1",))


async def test_a_persons_run_labels_their_write_where_the_target_asks(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("labels")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "p0")
    await run_reads.begin(org, "p0", PERSON)
    await _read(org, "run:p0", PERSON, "r1")
    assert (await _label(org, PERSON)).entries == ()
    person_writes = NamespaceLabelFacts(label_person_writes=True)
    await namespace_labels.put_settings(org, "c", person_writes, set_by="admin")
    assert (await _label(org, PERSON)).entries == ("r1#0",)
    await run_reads._mark_incomplete(org, PERSON, ["run:p0"], run_reads.Ident())
    with pytest.raises(DerivationPendingError):
        await _label(org, PERSON)


async def test_a_bots_write_for_one_person_carries_that_persons_entry(client: Any) -> None:
    org = unique_org("labels")
    await _read(org, "tok:jti-x::user:p1", X, "c", audience="user:p1")
    got = await _label(org, X, audience="user:p1")
    assert (got.entries, got.person) == (("user:p1/sa:x",), "p1")


async def test_a_working_namespace_passes_on_its_default_label(client: Any) -> None:
    org = unique_org("labels")
    working = NamespaceLabelFacts(default_label=("k",), working_for=("x",))
    await namespace_labels.put_settings(org, "w", working)
    assert await run_reads.entries_of(org, {"w"}, bot="x") == [ServedEntry("k", 0)]
    assert await run_reads.entries_of(org, {"w"}, bot="y") == [
        ServedEntry("k", 0),
        ServedEntry("w", 0),
    ]


async def test_a_user_erasure_finds_each_form_of_the_persons_entry(client: Any) -> None:
    org = unique_org("labels")
    for set_id, entries in (
        (1, ["user:p1"]),
        (2, ["r1#0", "user:p1/sa:x"]),
        (3, ["user:p10/sa:x"]),
        (4, ["r1#0"]),
    ):
        await label_sets.insert_set(org, "c~derived", set_id, entries, actor="sa:x")
    # A bot's read of a row labelled for P1 names P1 among its subjects.
    await _read(org, "run:x0", X, "user:p1/sa:x", audience="user:p1")
    await _read(org, "run:x1", X, "r1")
    # The erasure is recorded after the reads: its census counts the reads up to then.
    with erasure_mutations.recorded_scope(datetime.now(UTC) + timedelta(seconds=1)):
        held = await census.table_residue(org, "user_id", "P1", ch=client, spellings=["p1"])
        assert (held["loom.label_sets"], held["loom.run_reads"]) == (2, 1)
        assert await steps_labels.delete_label_sets_by_user(org, "P1") == 2
        await steps_ledgers.delete_run_reads_by_user(org, ["P1"])
        left = await census.table_residue(org, "user_id", "P1", ch=client, spellings=["p1"])
    assert (left["loom.label_sets"], left["loom.run_reads"]) == (0, 0)
    rows = await client.query_all(
        "SELECT label_set_id FROM loom.label_sets FINAL WHERE org = {org:String}"
        " ORDER BY label_set_id",
        {"org": org},
    )
    assert [r["label_set_id"] for r in rows] == [3, 4]
    reads = await client.query_all(
        "SELECT DISTINCT run_key FROM loom.run_reads WHERE org = {org:String}", {"org": org}
    )
    assert [r["run_key"] for r in reads] == ["run:x1"]


# --- Through the ops --------------------------------------------------------------------

NS, KEY, DOC = "notes", "meeting_hours", "people/p1.md"
GATEWAY = "gateway"  # the trusted caller of this process (`trusted_callers`)


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The real operations, gates, handlers and label scope over HTTP and MCP, on a server
    that requires a token and trusts `gateway`, in this process, beside this process's
    ClickHouse client; every replica runs this build."""
    if pg.enabled():
        pytest.skip("the cases read the stored rows from ClickHouse")
    from fastapi import FastAPI

    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.transport import http as http_transport
    from server.transport import mcp as mcp_transport

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "trusted_callers", GATEWAY)
    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    # The loader boot installs, with the memory plane's writer rules; put back after.
    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(namespace_labels, "_bot_of", namespace_labels._bot_of)
    namespace_labels.install(bot_of=run_reads.bot_family)
    machines._fleet.clear()
    run_reads._families.clear()
    async with _in_process.stores() as store:
        await revocation.refresh()
        app = FastAPI()
        http_transport.attach(app)
        mcp_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=60.0
        ) as http:
            yield store, http
    machines._fleet.clear()
    run_reads._families.clear()
    set_current_auth(None)


@dataclass(frozen=True)
class World:
    """An org whose namespace `notes` bot x writes and bot y reads; p1, a person who holds
    writer there and reads `r1`; p2, a person who reads `notes`; the trusted caller
    `gateway`, strict, which may act for p1; and an admin of `notes`."""

    store: Any
    http: httpx.AsyncClient
    org: str
    x: str
    y: str
    p1: str
    gateway: str
    admin: str

    async def op(self, token: str, op: str, body: dict[str, Any], **headers: str) -> Any:
        sent = {"Authorization": f"Bearer {token}", **headers}
        return await self.http.post(f"/v1/{op}", json={"org": self.org, **body}, headers=sent)

    async def ok(self, token: str, op: str, body: dict[str, Any], **headers: str) -> Any:
        r = await self.op(token, op, body, **headers)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    async def rows(self, table: str, key: str, value: str) -> list[dict[str, Any]]:
        """The stored rows of `table` whose `key` is `value`: their namespace, user and
        label."""
        return list(
            await self.store.query_all(
                f"SELECT namespace, user_id, input_namespaces FROM {table} FINAL"
                f" WHERE org = {{org:String}} AND {key} = {{v:String}}"
                " SETTINGS select_sequential_consistency = 1",
                {"org": self.org, "v": value},
            )
        )

    async def label_person_writes(self) -> int:
        row = await self.store.query_one(
            "SELECT label_person_writes FROM loom.namespace_label_settings FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " SETTINGS select_sequential_consistency = 1",
            {"org": self.org, "ns": NS},
        )
        return int(row["label_person_writes"]) if row else 0


@pytest_asyncio.fixture
async def world(served: tuple[Any, httpx.AsyncClient], mint_test_token: Any) -> World:
    from server.auth.jwt import mint_token

    store, http = served
    org, now = unique_org("write-label-rules"), naive_utc_now()
    account = {"org": org, "password_hash": "", "description": "", "tags": [], "active": True}
    account |= {"visibility": "private", "created_at": now, "updated_at": now}
    await register_rows(
        store,
        [
            {
                **account,
                "namespace": f"home-{p}",
                "owner_email": p,
                "contact_email": f"{p}@example.com",
            }
            for p in ("p1", "p2")
        ],
    )
    granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
    held = ((NS, "p1", "writer"), ("r1", "p1", "viewer"), (NS, "p2", "viewer"))
    await grant_rows(
        store,
        [
            {"org": org, "namespace": ns, "subject": s, "role": r, "version": 1, **granted}
            for ns, s, r in held
        ],
    )
    return World(
        store=store,
        http=http,
        org=org,
        x=mint_test_token(org=org, namespaces=[NS], roles=["writer"], subject="sa:x"),
        y=mint_test_token(org=org, namespaces=[NS], roles=["viewer"], subject="sa:y"),
        p1=mint_test_token(
            org=org,
            namespaces=[NS, "r1"],
            roles=["writer"],
            subject="p1",
            is_service_account=False,
            session_id=f"s-{uuid.uuid4().hex[:8]}",
            first_party=True,
        ),
        gateway=mint_token(
            GATEWAY,
            org,
            [NS],
            [],
            ns_roles={NS: "viewer"},
            ttl_seconds=600,
            bot_flags={"acting_for": "strict"},
        ),
        admin=mint_test_token(org=org, namespaces=[NS], roles=["admin"], subject="sa:ops"),
    )


async def _run_for_p1(w: World, run: str) -> dict[str, str]:
    """Bot x's run `run`, which read `notes` for p1 alone; the header that names it."""
    await run_reads.begin(w.org, run, X)
    await _read(w.org, f"run:{run}", X, NS, audience="user:p1")
    return {"X-Loom-Run-Id": run}


async def _memory(w: World, token: str, **more: Any) -> bool:
    """Whether `memory.get` serves p1's row of `KEY` to `token`."""
    body = {"namespace": NS, "agent": "a", "user_id": "p1", "memory_key": KEY}
    return bool((await w.ok(token, "memory.get", body | more.pop("body", {}), **more))["found"])


async def _document(w: World, token: str, **body: Any) -> bool:
    """Whether `knowledge.list` lists p1's document `DOC` to `token`."""
    listed = await w.ok(token, "knowledge.list", {"namespace": NS, **body})
    return DOC in {d["source_uri"] for d in listed["rows"]}


def _bounds(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Each read under the id bound, then past it, where every shadow's label sets are
    read in the subquery that applies the rule (`label_scope._admitted_sql`)."""
    yield "under the id bound"
    monkeypatch.setattr(label_scope, "SHADOW_IDS_BOUND_MAX", 0)
    yield "past the id bound"


async def test_a_bots_memory_for_one_person_is_that_persons_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    body = {"namespace": NS, "agent": "a", "memory_key": KEY, "value": "P1 meets before noon."}
    wrote = await w.ok(w.x, "memory.set", body, **await _run_for_p1(w, "z0"))
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, ["user:p1/sa:x"])
    assert await w.rows("loom.memory", "memory_key", KEY) == [
        {"namespace": f"{NS}~derived", "user_id": "p1", "input_namespaces": ["user:p1/sa:x"]}
    ]
    for_p1 = {"X-Loom-On-Behalf-Of": "p1"}
    for bound in _bounds(monkeypatch):
        assert await _memory(w, w.p1), bound
        # A strict caller reads as p1, as a delegation for p1 does.
        assert await _memory(w, w.gateway, **for_p1), bound
        assert await _memory(w, w.gateway, body={"audience": "user:p1"}, **for_p1), bound
        assert not await _memory(w, w.x), bound
        assert not await _memory(w, w.y), bound
        everyone = {"namespace": NS, "agent": "a", "user_id": "*"}
        listed = await w.ok(w.y, "memory.list", everyone)
        assert KEY not in {e["memory_key"] for e in listed["entries"]}, bound
        query = {"namespace": NS, "query": "meets before noon", "read_scope": "namespace"}
        found = await w.ok(w.y, "memory.search", query)
        assert KEY not in {h["memory_key"] for h in found["results"]}, bound


async def test_a_bots_document_for_one_person_is_read_by_that_bot_for_the_person_alone(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    body = {"namespace": NS, "source_uri": DOC, "content": "# P1\n\nMeets before noon.\n"}
    wrote = await w.ok(w.x, "knowledge.upsert", body, **await _run_for_p1(w, "z1"))
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, ["user:p1/sa:x"])
    assert await w.rows("loom.documents", "source_uri", DOC) == [
        {"namespace": f"{NS}~derived", "user_id": "p1", "input_namespaces": ["user:p1/sa:x"]}
    ]
    for bound in _bounds(monkeypatch):
        assert await _document(w, w.p1), bound
        assert await _document(w, w.x, audience="user:p1"), bound
        assert not await _document(w, w.x), bound  # never under no audience
        assert not await _document(w, w.x, audience="user:p2"), bound
        assert not await _document(w, w.y), bound
        assert not await _document(w, w.y, audience="user:p1"), bound


async def test_label_person_writes_is_set_over_http_alone_and_labels_a_persons_write(
    world: World,
) -> None:
    w = world
    await run_reads.begin(w.org, "p0", P1)
    await _read(w.org, "run:p0", P1, "r1")
    run = {"X-Loom-Run-Id": "p0"}
    note = {"namespace": NS, "agent": "a"}
    rota = {**note, "memory_key": "rota", "value": "The rota moves to Mondays."}
    before = await w.ok(w.p1, "memory.set", rota, **run)
    assert (before["label_checked"], before["input_namespaces"]) == (True, [])

    register = {"namespace": NS, "owner_email": "owner@example.com"}
    turned = await w.ok(w.admin, "namespace.register", {**register, "label_person_writes": True})
    assert turned["label_person_writes"] is True and await w.label_person_writes() == 1
    call = {"op": "namespace.register", "arguments": {**register, "label_person_writes": False}}
    rpc = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": call},
    }
    headers = {
        "Authorization": f"Bearer {w.admin}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    r = await w.http.post("/mcp", json=rpc, headers=headers)
    assert r.status_code == 200, r.text[:400]
    refused = r.json()["result"]
    assert refused.get("isError") is True, refused
    assert refused["structuredContent"]["code"] == "OP_NOT_ON_MCP", refused
    assert await w.label_person_writes() == 1

    rota_next = {**note, "memory_key": "rota_next", "value": "Cover swaps need a day's notice."}
    after = await w.ok(w.p1, "memory.set", rota_next, **run)
    assert after["input_namespaces"] == ["r1"]
    stored = await w.rows("loom.memory", "memory_key", "rota_next")
    assert [r["namespace"] for r in stored] == [f"{NS}~derived"]
    await run_reads._mark_incomplete(w.org, P1, ["run:p0"], run_reads.Ident())
    rota_last = {**note, "memory_key": "rota_last", "value": "Leave goes on the shared sheet."}
    pending = await w.op(w.p1, "memory.set", rota_last, **run)
    assert pending.status_code == 503, pending.text[:400]
    detail = pending.json()["detail"]
    assert (detail["reason"], detail["message"]) == (
        "derivation_pending",
        labels.RUN_INCOMPLETE_TEXT,
    )
    assert await w.rows("loom.memory", "memory_key", "rota_last") == []
