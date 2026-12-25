"""Labelled working-memory blocks against a real store (docs/architecture/labels.md,
"Working memory").

Through the ops, over HTTP in this process on a server that requires a token, against a
real ClickHouse: p1's personal agent writes a block into `c` citing a run that read `r1`
and p1's personal collection, and the block is stored in `c`'s derived shadow labelled
`r1` alone, its earlier row under `c` retired at the same version. A teammate who holds
`c` and not `r1` reads it as missing in `working_memory.get`, `working_memory.render` and
`context.pack`. The personal agent reads it back, with no reply naming the shadow. A bot
that renders it records `r1` in its run, and its next write into `c` is labelled `r1`. A
bot whose run read nothing has its `set` stored unlabelled with `label_checked` false and
counted, and its `append` and `replace` refused until it declares `labels: []`; a personal
agent's write with no run into a namespace that labels people's writes is refused. A
namespace erasure of `c` removes the block under both names. A bot's block for a person
is stored under the person's login handle as the directory spells it, and a user erasure
under that handle removes it. These cases read the stored rows from ClickHouse, so they
skip under the Postgres authority.

Under the Postgres authority, on a database of the test's own (LOOM_PG_DSN): a labelled
write moves the block's one row to the shadow, a reader without the label reads it as
missing and its render's limit still reaches the next block, and the erasure step of a
namespace and its shadow removes it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import machines, namespace_labels
from server.core import instances, label_scope, naming, pg
from server.core.datetimes import naive_utc_now
from server.core.label_scope import LabelScope
from server.core.set_ids import pg_int64, set_id
from server.erasure.app import saga_steps
from server.erasure.store import steps_memory, steps_pg
from server.memory.api.models_working_memory import (
    WorkingMemoryGetInput,
    WorkingMemoryRenderInput,
    WorkingMemorySetInput,
)
from server.memory.app import labels, run_reads
from server.memory.app import working_memory as wm
from server.memory.domain.labels import Claims, LabelSet, principal_of, run_key
from server.settings import settings
from tests.integration import _in_process
from tests.integration._pg_database import own_database
from tests.integration._resources import grant_rows, register_rows, unique_org

pytestmark = pytest.mark.asyncio

C, R1 = "c", "r1"
SHADOW = naming.shadow_of(C)
P1 = "p1@example.com"
HOME = "col-me-p1"  # p1's personal collection
# The block's identity: an agent's note under no user, session or run.
NOTE = {"namespace": C, "agent": "a", "block_key": "notes"}
# p1's personal agent, which reads as p1, and a bot; each run is of its token's subject.
AGENT = principal_of(
    Claims("sa:p1-agent", is_service_account=True, creator=P1, reads_as_creator=True)
)
BOT = principal_of(Claims("sa:bot", is_service_account=True))


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The real operations, gates, handlers and label scope over HTTP, on a server that
    requires a token, in this process, beside this process's ClickHouse client; every
    replica runs this build."""
    if pg.enabled():
        pytest.skip("the cases read the stored rows from ClickHouse")
    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(machines, "fleet_state", every_replica_current)
    monkeypatch.setattr(instances, "live_replicas_at", every_replica_current)
    monkeypatch.setattr(instances, "every_live_replica_at", lambda migration: True)
    # Whether the gate ever opened is put back after, so a later case does not read it as
    # lost.
    monkeypatch.setattr(run_reads._gate_state, "opened", run_reads._gate_state.opened)
    # The loader boot installs, with the memory plane's writer rules; put back after.
    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(namespace_labels, "_bot_of", namespace_labels._bot_of)
    namespace_labels.install(bot_of=run_reads.bot_family)
    machines._fleet.clear()
    run_reads._families.clear()
    async with _in_process.stores() as store:
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)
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
    """An org where p1 writes `c` and reads `r1` and their personal collection; p1's
    personal agent; a teammate who reads `c` alone; and a bot that writes `c` and reads
    `r1`."""

    store: Any
    http: httpx.AsyncClient
    org: str
    agent: str
    teammate: str
    bot: str

    async def op(self, token: str, op: str, body: dict[str, Any], **headers: str) -> Any:
        sent = {"Authorization": f"Bearer {token}", **headers}
        return await self.http.post(f"/v1/{op}", json={"org": self.org, **body}, headers=sent)

    async def ok(self, token: str, op: str, body: dict[str, Any], **headers: str) -> Any:
        r = await self.op(token, op, body, **headers)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        assert SHADOW not in r.text, f"{op} named the shadow"
        return r.json()

    async def refused(self, token: str, op: str, body: dict[str, Any], **headers: str) -> Any:
        """The 422 refusal's detail."""
        r = await self.op(token, op, body, **headers)
        assert r.status_code == 422, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()["detail"]

    async def rows(self) -> list[dict[str, Any]]:
        """The stored rows under both names, every column, a tombstone too, oldest first."""
        return list(
            await self.store.query_all(
                "SELECT * FROM loom.working_memory FINAL"
                " WHERE org = {org:String} AND namespace IN {names:Array(String)}"
                " ORDER BY version, namespace SETTINGS select_sequential_consistency = 1",
                {"org": self.org, "names": [C, SHADOW]},
            )
        )


@pytest_asyncio.fixture
async def world(served: tuple[Any, httpx.AsyncClient], mint_test_token: Any) -> World:
    from server.auth.jwt import mint_token

    store, http = served
    org, now = unique_org("wm-labels"), naive_utc_now()
    account = {"org": org, "password_hash": "", "description": "", "tags": [], "active": True}
    account |= {"visibility": "private", "created_at": now, "updated_at": now}
    await register_rows(
        store, [{**account, "namespace": HOME, "owner_email": P1, "contact_email": P1}]
    )
    granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
    held = ((C, P1, "writer"), (R1, P1, "viewer"), (HOME, P1, "writer"))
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
        agent=mint_token(
            AGENT.subject,
            org,
            [C, R1, HOME],
            ["writer"],
            ttl_seconds=600,
            creator=P1,
            reads_as_creator=True,
        ),
        teammate=mint_test_token(org=org, namespaces=[C], roles=["viewer"], subject="sa:mate"),
        bot=mint_test_token(org=org, namespaces=[C, R1], roles=["writer"], subject=BOT.subject),
    )


def _identity(org: str) -> dict[str, Any]:
    """The block's stored identity: `NOTE`'s, under no user, session or run."""
    return {
        "org": org,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "block_key": "notes",
    }


async def _read(org: str, run: str, p: Any, *names: str) -> None:
    """Run `run` of `p`, which read `names`."""
    await run_reads.begin(org, run, p)
    ident = run_reads.Ident(actor=p.subject)
    await run_reads.store.insert(
        [run_reads._row(org, f"run:{run}", "read", n, 0, "", p, ident) for n in names]
    )


async def _found(w: World, token: str) -> bool:
    return bool((await w.ok(token, "working_memory.get", NOTE))["found"])


async def _rendered(w: World, token: str, **headers: str) -> str:
    keys = {k: v for k, v in NOTE.items() if k != "block_key"}
    return str((await w.ok(token, "working_memory.render", keys, **headers))["rendered"])


async def _packed(w: World, token: str) -> dict[str, str]:
    body = {"namespace": C, "agent": "a", "only_sections": ["working_memory"]}
    return dict((await w.ok(token, "context.pack", body))["sections"])


async def test_a_block_written_from_a_restricted_read_reaches_its_readers_alone(
    world: World,
) -> None:
    w = world
    plain = await w.ok(w.agent, "working_memory.set", {**NOTE, "content": "Ship on Friday."})
    assert (plain["label_checked"], plain["input_namespaces"]) == (True, [])
    await _read(w.org, "x0", AGENT, R1, HOME)
    cited = {**NOTE, "content": "Ship once the R1 audit clears.", "derived_from_run": "x0"}
    wrote = await w.ok(w.agent, "working_memory.set", cited)
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, [R1])
    # The block moved to the shadow, labelled r1 alone (p1's personal collection left
    # out) and citing the run, and its row under `c` was retired at the new row's version.
    # Both keep the block's first write time, and carry the write's time.
    retired, stored = await w.rows()
    first, now = retired["created_at"], stored["updated_at"]
    block = {**_identity(w.org), "char_limit": 4096, "created_at": first, "updated_at": now}
    assert [retired, stored] == [
        {
            **block,
            "namespace": C,
            "content": "Ship on Friday.",
            "tombstoned_at": now,
            "version": wrote["version"],
            "input_namespaces": [],
            "label_set_id": 0,
            "reach_removed": [],
            "derived_from_run": "",
        },
        {
            **block,
            "namespace": SHADOW,
            "content": cited["content"],
            "tombstoned_at": None,
            "version": wrote["version"],
            "input_namespaces": ["r1#0"],
            "label_set_id": set_id(["r1#0"]),
            "reach_removed": [],
            "derived_from_run": "x0",
        },
    ]
    assert first <= now

    assert not await _found(w, w.teammate)
    assert await _rendered(w, w.teammate) == ""
    assert "working_memory" not in await _packed(w, w.teammate)

    assert await _found(w, w.agent)
    assert "R1 audit" in await _rendered(w, w.agent)
    assert "R1 audit" in (await _packed(w, w.agent))["working_memory"]


async def test_a_bot_that_renders_a_labelled_block_carries_its_label(world: World) -> None:
    w = world
    await _read(w.org, "x0", AGENT, R1)
    cited = {**NOTE, "content": "Ship once the R1 audit clears.", "derived_from_run": "x0"}
    await w.ok(w.agent, "working_memory.set", cited)

    await run_reads.begin(w.org, "b0", BOT)
    run = {"X-Loom-Run-Id": "b0"}
    assert "R1 audit" in await _rendered(w, w.bot, **run)
    assert "r1#0" in (await run_reads.reads_of(w.org, run_key("b0"))).entries
    note = {"namespace": C, "agent": "a", "memory_key": "ship_date", "value": "After the audit."}
    wrote = await w.ok(w.bot, "memory.set", note, **run)
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, [R1])


async def test_a_bots_write_from_a_run_that_read_nothing_is_unchecked_or_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stable `set` stores the block unlabelled and counts it; the experimental
    `append` and `replace` refuse it, until it declares its text from outside Loom."""
    w = world
    missing: list[str] = []
    monkeypatch.setattr(labels.metrics, "count_write_derivation_missing", missing.append)
    await run_reads.begin(w.org, "b1", BOT)
    run = {"X-Loom-Run-Id": "b1"}
    wrote = await w.ok(w.bot, "working_memory.set", {**NOTE, "content": "Ship on Friday."}, **run)
    assert (wrote["label_checked"], wrote["label_unchecked_reason"]) == (
        False,
        "derivation_required",
    )
    assert wrote["input_namespaces"] == [] and missing == ["working_memory.set"]
    stored = await w.rows()
    assert [
        (r["namespace"], r["content"], r["tombstoned_at"], r["label_set_id"]) for r in stored
    ] == [(C, "Ship on Friday.", None, 0)]

    changes = {
        "working_memory.append": {"addition": "Tag the release."},
        "working_memory.replace": {"old": "Friday", "new": "Monday"},
    }
    for op, change in changes.items():
        detail = await w.refused(w.bot, op, {**NOTE, **change}, **run)
        assert (detail["reason"], detail["namespaces"]) == ("derivation_required", []), op
    assert await w.rows() == stored and missing == ["working_memory.set"]

    outside = {**NOTE, **changes["working_memory.append"], "labels": []}
    declared = await w.ok(w.bot, "working_memory.append", outside, **run)
    assert (declared["label_checked"], declared["input_namespaces"]) == (True, [])
    *_, head = await w.rows()
    assert (head["namespace"], head["content"], head["label_set_id"]) == (
        C,
        "Ship on Friday.\nTag the release.",
        0,
    )


async def test_a_personal_agents_write_with_no_run_is_refused_where_persons_writes_are_labelled(
    world: World,
) -> None:
    w = world
    person_writes = namespace_labels.NamespaceLabelFacts(label_person_writes=True)
    await namespace_labels.put_settings(w.org, C, person_writes, set_by="admin")
    for op, change in (
        ("working_memory.set", {"content": "Ship on Friday."}),
        ("working_memory.append", {"addition": "Tag the release."}),
        ("working_memory.replace", {"old": "Friday", "new": "Monday"}),
    ):
        detail = await w.refused(w.agent, op, {**NOTE, **change})
        assert (detail["reason"], detail["setting"]) == (
            "derivation_required",
            "label_person_writes",
        ), op
    assert await w.rows() == []


async def test_a_namespace_erasure_removes_the_block_under_both_names(world: World) -> None:
    w = world
    await w.ok(w.agent, "working_memory.set", {**NOTE, "content": "Ship on Friday."})
    await _read(w.org, "x0", AGENT, R1)
    cited = {**NOTE, "content": "Ship once the R1 audit clears.", "derived_from_run": "x0"}
    await w.ok(w.agent, "working_memory.set", cited)
    assert {r["namespace"] for r in await w.rows()} == {C, SHADOW}

    async with saga_steps.erased_scope(w.org, "namespace", C, ch=w.store) as scope:
        assert SHADOW in scope
        await steps_memory.delete_working_memory_by_namespace(w.org, scope, ch=w.store)
    assert await w.rows() == []


async def test_a_block_for_a_person_is_stored_under_their_handle_and_erased_with_them(
    world: World,
) -> None:
    """A bot's block labelled for a person whose login handle has capitals (`Pat`) is
    refused under the label's lower-cased spelling, naming the handle, and stored under the
    handle, where a user erasure under that handle removes it."""
    w, now = world, naive_utc_now()
    account = {"org": w.org, "password_hash": "", "description": "", "tags": [], "active": True}
    account |= {"visibility": "private", "created_at": now, "updated_at": now}
    pat = {"namespace": "col-me-pat", "owner_email": "Pat", "contact_email": ""}
    await register_rows(w.store, [{**account, **pat}])
    note = {**NOTE, "content": "Pat asked to ship on Friday.", "labels": ["user:pat"]}

    detail = await w.refused(w.bot, "working_memory.set", {**note, "user_id": "pat"})
    assert detail["reason"] == "person_entry_user" and "'Pat'" in detail["message"], detail
    assert await w.rows() == []
    await w.ok(w.bot, "working_memory.set", {**note, "user_id": "Pat"})
    [row] = await w.rows()
    assert (row["namespace"], row["user_id"], row["tombstoned_at"]) == (SHADOW, "Pat", None)
    assert any(e.startswith("user:pat") for e in row["input_namespaces"]), row

    await steps_memory.delete_working_memory_by_user(w.org, "Pat", ch=w.store)
    assert await w.rows() == []


# --- Under the Postgres authority ---------------------------------------------------------

ORG = unique_org("wm-labels-pg")
IDENTITY = {"org": ORG, "namespace": C, "agent": "a"}
FROM_R1 = LabelSet(("r1#0",), (), "person", "personal_agent")


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


def _reads(monkeypatch: pytest.MonkeyPatch, *, r1: bool) -> None:
    """The request's label scope of `c`: with `r1`, it reads the shadow's `[r1#0]` set."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        shadows = {SHADOW: (set_id(FROM_R1.entries),)} if r1 else {}
        return LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", load)


async def test_a_labelled_block_under_postgres_is_hidden_and_erased_with_its_namespace(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    unlabelled = LabelSet((), (), "person", "personal_agent")
    for key, content in (("notes", "Ship on Friday."), ("plan", "Freeze on Thursday.")):
        block = WorkingMemorySetInput(**IDENTITY, block_key=key, content=content)
        await wm.handle_working_memory_set(block, label=unlabelled)
    first = await pg.fetchval(
        "SELECT created_at FROM loom.working_memory WHERE block_key = 'notes'"
    )
    secret = WorkingMemorySetInput(**IDENTITY, block_key="notes", content="After the audit.")
    wrote = await wm.handle_working_memory_set(secret, label=FROM_R1)
    stored = [
        dict(r) for r in await pg.fetch("SELECT * FROM loom.working_memory ORDER BY block_key")
    ]
    assert [(r["namespace"], r["block_key"]) for r in stored] == [(SHADOW, "notes"), (C, "plan")]
    # The block keeps its first write time; its set id is stored signed.
    assert stored[0] == {
        **IDENTITY,
        "namespace": SHADOW,
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "block_key": "notes",
        "content": "After the audit.",
        "char_limit": 4096,
        "created_at": first,
        "updated_at": stored[0]["updated_at"],
        "version": wrote.version,
        "input_namespaces": ["r1#0"],
        "label_set_id": pg_int64(set_id(["r1#0"])),
        "reach_removed": [],
        "derived_from_run": "",
    }
    assert stored[0]["updated_at"] >= first

    get = WorkingMemoryGetInput(**IDENTITY, block_key="notes")
    _reads(monkeypatch, r1=True)
    assert (await wm.handle_working_memory_get(get)).content == "After the audit."
    _reads(monkeypatch, r1=False)
    assert not (await wm.handle_working_memory_get(get)).found
    # The hidden block sorts first, and takes no place of the render's limit.
    one = await wm.handle_working_memory_render(WorkingMemoryRenderInput(**IDENTITY, limit=1))
    assert [b.block_key for b in one.blocks] == ["plan"]

    names = [C, naming.shadow_of(C)]  # a namespace erasure names the shadow beside it
    assert await steps_pg.delete_pg_working_memory_by_namespace(ORG, names) == 2
    assert await pg.fetch("SELECT 1 FROM loom.working_memory") == []
