"""A labelled write's label state in a real ClickHouse: `labels.record_write` stores the
set under the shadow and each removal entry once, with sequential reads seeing them, the
loader reads the set back, and a shadow's condition past the id bound runs as a subquery
of `loom.label_sets`.

The fleet gate over HTTP, with the operations served in this process and the fleet's
answer set by the test: while a live replica lacks the label migration, `ops.capabilities`
reads `pending` and a labelled `memory.set` answers 503 `rollout_incomplete` and stores
nothing; while one lacks the label columns, so does a write whose only change is a removal
(an org-readable code namespace, which every member reaches). Once every replica runs
them, the capability reads `enforced` and the labelled write is served only to a reader
of both namespaces. The removal waits for the label columns alone: it is stored on an
unlabelled row of the target while a replica still lacks the label migration, as it is once
every replica runs it.

For an audience, over HTTP and MCP: a labelled row is served only when the audience reads
every namespace of its label as well as the target, and the target's own rows stay
served. A search for that audience by a reader of the label counts the labelled row under
`withheld.label` and does not serve it."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from server.auth import namespace_labels
from server.core import ch, instances, label_scope
from server.core.label_scope import AdmitContext, LabelScope
from server.memory.app import labels
from server.memory.domain.labels import LabelSet
from server.memory.store import label_sets
from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.integration.label_world import boot_label_loader

pytestmark = pytest.mark.asyncio

VALUE = "The r1 incident review names three follow-ups for the platform team."


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    labels._known_sets.clear()
    labels._known_removals.clear()
    yield connected
    labels._known_sets.clear()
    labels._known_removals.clear()
    await connected.disconnect()


async def _count(client: Any, table: str, org: str) -> int:
    rows = await client.query_all(
        f"SELECT count() AS n FROM {table} FINAL WHERE org = {{org:String}}", {"org": org}
    )
    return int(rows[0]["n"])


async def _memory_row(client: Any, org: str, label_set_id: int) -> None:
    """One row of `c~derived` under `label_set_id`."""
    row = {
        "org": org,
        "namespace": "c~derived",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "summary",
        "memory_type": "semantic",
        "value": "a summary of r1",
        "version": 1,
        "memory_id": str(uuid.uuid4()),
        "label_set_id": label_set_id,
        "input_namespaces": ["r1#0"],
    }
    await client.insert("loom.memory", [row])


async def test_a_labelled_write_stores_its_set_and_removal_once(client: Any) -> None:
    org = unique_org("shadow")
    label = LabelSet(("r1#0", "r2#0"), ("e1#0:everyone",), "bot", "agent")
    await labels.record_write(org, "c", label, actor="sa:x")
    assert await _count(client, "loom.label_sets", org) == 1
    assert await _count(client, "loom.label_removals", org) == 1
    held = await label_sets.removal_entries(org, "c", [("e1", 0, "everyone")])
    entry = held[("e1", 0, "everyone")]
    assert (entry.est_rows, entry.cleared, entry.actor) == (0, False, "sa:x")
    version = "SELECT version FROM loom.label_sets FINAL WHERE org = {org:String}"
    stored = await client.query_all(version, {"org": org})
    labels._known_sets.clear()
    labels._known_removals.clear()
    await labels.record_write(org, "c", label, actor="sa:x")  # both are held live
    assert await _count(client, "loom.label_removals", org) == 1
    assert await client.query_all(version, {"org": org}) == stored  # no second set row
    sets = await namespace_labels.shadow_sets(org, ["c~derived"])
    assert sets["c~derived"].sets == (
        namespace_labels.ShadowSet(label.label_set_id, ("r1#0", "r2#0")),
    )


async def test_a_shadow_past_the_id_bound_reads_its_sets_in_a_subquery(client: Any) -> None:
    org = unique_org("shadow")
    label = LabelSet(("r1#0",), (), "bot", "agent")
    await labels.record_write(org, "c", label, actor="sa:x")
    ids = (label.label_set_id, *range(1, label_scope.SHADOW_IDS_BOUND_MAX + 1))
    scope = LabelScope(
        targets=("c",),
        shadows={"c~derived": ids},
        org=org,
        admit=AdmitContext(frozenset({"r1#0"})),
    )
    params: dict[str, Any] = {"org": org}
    condition = label_scope.namespaces_sql(scope, params)
    assert "loom.label_sets" in condition
    sql = f"SELECT count() AS n FROM loom.memory FINAL WHERE org = {{org:String}} AND {condition}"
    rows = await client.query_all(sql, params)
    assert int(rows[0]["n"]) == 0
    # Past the bound the subquery admits the stored set the bound ids hold too.
    await _memory_row(client, org, label.label_set_id)
    rows = await client.query_all(sql, params)
    assert int(rows[0]["n"]) == 1


@dataclass
class Served:
    """The operations over HTTP and MCP in this process, for one org; `behind` holds the
    migrations some live replica does not run yet."""

    http: httpx.AsyncClient
    org: str
    behind: set[int]
    mint: Any

    def bot(self, *namespaces: str) -> str:
        """A writer bot's token on `namespaces`."""
        subject = f"sa:gate-{uuid.uuid4().hex[:6]}"
        return str(self.mint(org=self.org, namespaces=list(namespaces), subject=subject))

    def reader(self, *namespaces: str) -> str:
        """A person's viewer token on `namespaces`."""
        return str(
            self.mint(
                org=self.org,
                namespaces=list(namespaces),
                roles=["viewer"],
                subject=f"reader-{uuid.uuid4().hex[:6]}@example.com",
                is_service_account=False,
            )
        )

    async def post(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        return await self.http.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {token}"},
        )

    async def ok(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.post(token, op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    async def found(self, token: str, namespace: str, key: str, **more: Any) -> dict[str, Any]:
        at = {"namespace": namespace, "agent": "x", "memory_key": key, **more}
        return await self.ok(token, "memory.get", at)

    async def mcp(self, token: str, op: str, body: dict[str, Any]) -> str:
        """The result of a `loom_op` call of `op` over MCP, as JSON text."""
        call = {"name": "loom_op", "arguments": {"op": op, "arguments": {"org": self.org, **body}}}
        r = await self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert result.get("isError") is not True, result
        return json.dumps(result)

    async def capability(self, token: str) -> str:
        return str((await self.ok(token, "ops.capabilities", {}))["write_labels"])


@pytest.fixture
async def served(monkeypatch: pytest.MonkeyPatch, mint_test_token: Any) -> AsyncIterator[Served]:
    """The real operations, gates, handlers and label scope over HTTP and MCP in this
    process, on a server that requires a token. This process sends no heartbeat, so the
    fleet is what the test sets, and records no read: each write here declares its label."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.memory.app import run_reads
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport import mcp as mcp_transport
    from server.transport.request_scope import HTTPApplication

    behind: set[int] = set()

    def at(migration: int) -> bool:
        # A replica that lacks a migration lacks every later one too.
        return all(migration < lacked for lacked in behind)

    async def fleet_state(_ch: Any, migration: int) -> bool | None:
        return at(migration)

    async def fleet_state_cached(migration: int) -> bool | None:
        return at(migration)

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    # Under `machines.fleet_at` and the cached gates alike.
    monkeypatch.setattr(instances, "fleet_state", fleet_state)
    monkeypatch.setattr(instances, "fleet_state_cached", fleet_state_cached)

    async def gate() -> str:
        return "closed"

    monkeypatch.setattr(run_reads, "gate", gate)
    boot_label_loader(monkeypatch)
    async with _in_process.stores():
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)
        mcp_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=60.0
        ) as http:
            yield Served(http, unique_org("label-gate"), behind, mint_test_token)
    set_current_auth(None)


def _rollout_incomplete(r: httpx.Response) -> None:
    from server.auth import machines

    assert r.status_code == 503, r.text[:400]
    detail = r.json()["detail"]
    assert (detail["code"], detail["reason"], detail["retry_after_s"]) == (
        "OVERLOADED",
        "rollout_incomplete",
        30,
    )
    assert detail["message"] == machines.ROLLOUT_INCOMPLETE
    assert r.headers["Retry-After"] == "30"


async def _stored(org: str, key: str) -> list[tuple[Any, ...]] | None:
    """The live rows of `key` in `org`, wherever they are stored, with their label columns;
    None under the Postgres authority, whose heads live in Postgres."""
    from server.core import pg

    if pg.enabled():
        return None
    rows = await ch.get_client().query_all(
        "SELECT namespace, label_set_id, input_namespaces, reach_removed FROM loom.memory FINAL"
        " WHERE org = {org:String} AND memory_key = {key:String} AND tombstoned_at IS NULL",
        {"org": org, "key": key},
    )
    return [
        (
            str(r["namespace"]),
            int(r["label_set_id"]),
            list(r["input_namespaces"]),
            list(r["reach_removed"]),
        )
        for r in rows
    ]


async def _label_state(org: str) -> tuple[int, int] | None:
    """How many label sets and removal entries `org` holds in ClickHouse; None under the
    Postgres authority, which keeps them in Postgres."""
    from server.core import pg

    if pg.enabled():
        return None
    client = ch.get_client()
    return (
        await _count(client, "loom.label_sets", org),
        await _count(client, "loom.label_removals", org),
    )


async def test_a_labelled_write_waits_for_every_replica_and_stores_nothing_before(
    served: Served,
) -> None:
    s, tag = served, uuid.uuid4().hex[:6]
    r1, c = f"r1-{tag}", f"c-{tag}"
    bot, both = s.bot(r1, c), s.reader(c, r1)
    incident = {"namespace": r1, "agent": "x", "memory_key": "incident", "value": VALUE}
    # The bot has read nothing: its seed is content from outside Loom.
    await s.ok(bot, "memory.set", {**incident, "labels": []})
    write = {"namespace": c, "agent": "x", "memory_key": "summary", "value": VALUE, "labels": [r1]}

    s.behind.add(label_scope.LABEL_MIGRATION)
    assert await s.capability(both) == "pending"
    _rollout_incomplete(await s.post(bot, "memory.set", write))
    assert (await s.found(both, c, "summary"))["found"] is False
    assert await _stored(s.org, "summary") in ([], None)
    assert await _label_state(s.org) in ((0, 0), None)

    s.behind.clear()
    assert await s.capability(both) == "enforced"
    out = await s.ok(bot, "memory.set", write)
    assert (out["label_checked"], out["input_namespaces"]) == (True, [r1]), out
    got = await s.found(both, c, "summary")
    # The row the write stored, by its id: `memory.get` names a namespace only on a private
    # note, and no answer names the shadow.
    assert (got["found"], got["memory_id"], got["value"]) == (True, out["memory_id"], VALUE)
    assert "~derived" not in json.dumps(got)
    assert (await s.found(s.reader(c), c, "summary"))["found"] is False
    stored = await _stored(s.org, "summary")
    if stored is not None:
        [(namespace, set_id, entries, removed)] = stored
        assert (namespace, set_id != 0, entries, removed) == (f"{c}~derived", True, [f"{r1}#0"], [])
        assert await _label_state(s.org) == (1, 0)


async def test_a_write_that_only_removes_waits_for_every_replica_to_apply_removals(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    s, tag = served, uuid.uuid4().hex[:6]
    code, c = f"code-a-{tag}", f"c-{tag}"
    entry = {"org": s.org, "namespace": code, "repo": f"example/{code}", "org_readable": True}
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    bot, reader = s.bot(c), s.reader(c)
    write = {"namespace": c, "agent": "x", "memory_key": "notes", "value": VALUE, "labels": [code]}

    s.behind.add(label_scope.LABEL_READER_MIGRATION)
    _rollout_incomplete(await s.post(bot, "memory.set", write))
    assert (await s.found(reader, c, "notes"))["found"] is False
    assert await _stored(s.org, "notes") in ([], None)
    assert await _label_state(s.org) in ((0, 0), None)

    # Every replica has the label columns and one lacks the label migration: a write whose
    # label only removes waits for no later migration.
    s.behind.clear()
    s.behind.add(label_scope.LABEL_MIGRATION)
    out = await s.ok(bot, "memory.set", write)
    assert (out["label_checked"], out["input_namespaces"]) == (True, []), out
    got = await s.found(reader, c, "notes")
    assert (got["found"], got["memory_id"]) == (True, out["memory_id"])
    stored = await _stored(s.org, "notes")
    if stored is not None:
        assert stored == [(c, 0, [], [f"{code}#0:org_readable"])]
        assert await _label_state(s.org) == (0, 1)

    # Every replica current: the same removal is stored and served alike, its entry once.
    s.behind.clear()
    later = {**write, "memory_key": "notes_next", "value": "The on-call rota moves to Mondays."}
    out = await s.ok(bot, "memory.set", later)
    assert (out["label_checked"], out["input_namespaces"], out["noop"]) == (True, [], False), out
    got = await s.found(reader, c, "notes_next")
    assert (got["found"], got["memory_id"]) == (True, out["memory_id"])
    stored = await _stored(s.org, "notes_next")
    if stored is not None:
        assert stored == [(c, 0, [], [f"{code}#0:org_readable"])]
        assert await _label_state(s.org) == (0, 1)


async def test_an_audience_is_served_a_labelled_row_only_when_it_reads_its_whole_label(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader of `c`, `r1` and `r2` is served the rows of `c` labelled `{r1}` and
    `{r1, r2}` beside its own. For an audience that reads `c` and `r1` only, the read serves
    the `{r1}` row and withholds the `{r1, r2}` one, over HTTP and MCP, and a search reads
    partial for the audience. For the public, which reads `c` only, it serves neither
    labelled row. The target's own row is served to each. What each audience reads is set
    by the test: the grants that decide it are the directory's."""
    from server.auth import reach

    s, tag = served, uuid.uuid4().hex[:6]
    r1, r2, c = f"r1-{tag}", f"r2-{tag}", f"c-{tag}"
    plain, one, both = f"plain-{tag}", f"one-{tag}", f"both-{tag}"
    reads = {"everyone": frozenset({c, r1}), "public": frozenset({c})}

    async def audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return reads[audience.kind]

    monkeypatch.setattr(reach, "_namespaces", audience_reads)
    bot = s.bot(r1, r2, c)
    # The bot has read nothing: each seed, and the target's own row below, is content from
    # outside Loom (`labels: []`).
    for ns in (r1, r2):
        source = {"namespace": ns, "agent": "x", "memory_key": "source", "value": VALUE}
        await s.ok(bot, "memory.set", {**source, "labels": []})
    # Unrelated texts, so no write is folded into another's row.
    for key, label, value in (
        (plain, [], "The platform team rotates the on-call schedule every Monday."),
        (one, [r1], VALUE),
        (both, [r1, r2], "The budget plan moves the database upgrade to the autumn."),
    ):
        write = {"namespace": c, "agent": "x", "memory_key": key, "value": value}
        out = await s.ok(bot, "memory.set", {**write, "labels": label})
        assert set(out.get("input_namespaces") or ()) == set(label), out

    reader = s.reader(c, r1, r2)
    served_to = {None: {plain, one, both}, "everyone": {plain, one}, "public": {plain}}
    for audience, keys in served_to.items():
        sent = {"audience": audience} if audience else {}
        listed = await s.ok(reader, "memory.list", {"namespace": c, "agent": "x", **sent})
        assert {e["memory_key"] for e in listed.get("entries", [])} & {plain, one, both} == keys
        text = await s.mcp(reader, "memory.list", {"namespace": c, "agent": "x", **sent})
        assert {k for k in (plain, one, both) if k in text} == keys, audience
        assert "~derived" not in text
        for key in (plain, one, both):
            got = await s.found(reader, c, key, **sent)
            assert got["found"] is (key in keys), (audience, key)

    query = {"namespace": c, "query": "incident review follow-ups"}

    async def searched() -> dict[str, Any] | None:
        out = await s.ok(reader, "memory.search", {**query, "audience": "everyone"})
        hits = {h.get("memory_key") for h in out.get("results", [])}
        return out if one in hits else None

    out = await eventually(searched, max_wait=60.0, description="the {r1} row searchable")
    assert both not in {h.get("memory_key") for h in out["results"]}
    coverage = out["coverage"]
    assert coverage["complete"] is False, coverage
    assert any(leg.get("reason") == "audience" for leg in coverage["legs"]), coverage


async def test_a_search_for_an_audience_counts_the_rows_it_withheld_for_their_label(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row of `c` labelled `{r}` beside one of `c` alone, and an audience that reads `c`
    and not `r`. A search over a reader's namespaces for that audience, by a reader of
    both, serves the unlabelled row and counts the labelled one under `withheld.label`;
    a question whose filter leaves the labelled row out counts nothing and reads whole.
    A reader of `c` alone, who could not read the labelled row, is counted nothing and
    reads no leg partial. What the audience reads is set by the test."""
    from server.auth import reach

    s, tag = served, uuid.uuid4().hex[:6]
    r, c = f"r-{tag}", f"c-{tag}"
    plain, labelled = f"plain-{tag}", f"labelled-{tag}"

    async def audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({c})

    monkeypatch.setattr(reach, "_namespaces", audience_reads)
    bot = s.bot(r, c)
    source = {"namespace": r, "agent": "x", "memory_key": "source", "value": VALUE}
    await s.ok(bot, "memory.set", {**source, "labels": []})
    for key, label, value, tags in (
        (plain, [], "The platform team rotates the on-call schedule every Monday.", ["rota"]),
        (labelled, [r], VALUE, ["review"]),
    ):
        write = {"namespace": c, "agent": "x", "memory_key": key, "value": value, "tags": tags}
        out = await s.ok(bot, "memory.set", {**write, "labels": label})
        assert set(out.get("input_namespaces") or ()) == set(label), out
    query = {
        "namespace": c,
        "query": "incident review follow-ups",
        "namespace_scope": "all_mine",
        "audience": "everyone",
        "coverage": "full",
    }
    reader = s.reader(c, r)

    async def counted() -> dict[str, Any]:
        out = await s.ok(reader, "memory.search", query)
        return out if out["coverage"].get("withheld", {}).get("label") else {}

    out = await eventually(counted, max_wait=60.0, description="the {r} row counted")
    assert labelled not in {h.get("memory_key") for h in out["results"]}
    assert out["coverage"]["withheld"]["label"] == 1, out["coverage"]
    # The labelled row is filtered out of the question: nothing to count, nothing uncounted.
    out = await s.ok(reader, "memory.search", {**query, "exclude_tags": ["review"]})
    assert "label" not in out["coverage"].get("withheld", {}), out["coverage"]
    assert not any(leg.get("reason") == "audience" for leg in out["coverage"]["legs"])
    out = await s.ok(s.reader(c), "memory.search", query)
    assert "label" not in out["coverage"].get("withheld", {}), out["coverage"]
    assert not any(leg.get("reason") == "audience" for leg in out["coverage"]["legs"])
