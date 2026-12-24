"""One session's receipt and the list of sessions, from the calls a coding client makes: its
recalls, saves, turns and run, over HTTP and MCP on a server that requires a token.

The real operations, gates and handlers, served in this process (`_in_process.served`). What
a model or a background pass costs is written as the ledger row it leaves, since the test
stack's providers are free. Runs under both authorities (the `integration-postgres` job
names the file). Skips without LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth.delegation import Delegated
from server.auth.jwt import mint_token
from server.core import instances, pg
from server.core.ch import get_client
from server.identity.app.me_service_accounts import save_token
from server.memory.app import pg_admission, read_batch
from server.memory.store import pg_memory, usage
from server.observability.events import get_emitter
from server.tasks.domain.session_runs import session_run_id
from tests.integration import _in_process
from tests.integration._resources import (
    grant_row,
    grant_rows,
    past_admission_contention,
    unique_org,
)

TEAM, ANA = "payments", "ana@loom.test"
S = "sess-one"
FACTS = {
    "retry-limit": "The payment retry limit is five attempts",
    "ledger-freeze": "The payment ledger is frozen on the last day of a month",
}


class Desk:
    """Ana, a writer of the team who is no admin, at one coding client."""

    def __init__(self, http: httpx.AsyncClient, mint: Callable[..., str]) -> None:
        self.http, self.org, self.mint = http, unique_org("session-receipt"), mint
        self.ana = self.person(ANA, "writer")
        self.boss = self.person("boss@loom.test", "admin")

    def person(self, subject: str, role: str, *, namespace: str = TEAM) -> str:
        return self.mint(
            org=self.org,
            subject=subject,
            namespaces=[namespace],
            roles=[role],
            is_service_account=False,
        )

    def outsiders(self) -> list[str]:
        """A reader of another namespace, and one of the team, none of whose calls are Ana's."""
        return [
            self.person("bob@loom.test", "viewer", namespace="web"),
            self.person("carl@loom.test", "viewer"),
        ]

    async def post(
        self, op: str, body: dict[str, Any], *, token: str = "", **labels: str
    ) -> dict[str, Any]:
        """The answer of `op`, called with `labels` as its `X-Loom-` headers."""
        headers = {f"X-Loom-{k.replace('_', '-')}": v for k, v in labels.items()}
        r = await past_admission_contention(
            lambda: self.http.post(
                f"/v1/{op}",
                json={"org": self.org, **body},
                headers={"Authorization": f"Bearer {token or self.ana}", **headers},
                timeout=60,
            )
        )
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        return dict(r.json())

    async def team(self, op: str, **body: Any) -> dict[str, Any]:
        """A call of Ana's client in the team, as part of session S."""
        return await self.post(op, {"namespace": TEAM, "agent": "dev", **body}, conversation_id=S)

    async def mcp(self, op: str, connection: str, session: str = "", **arguments: Any) -> None:
        """One op called over the MCP connection `connection`, which declares `session`."""
        sent = {"org": self.org, "namespace": TEAM, "agent": "dev", **arguments}
        await self.tool("loom_op", connection, session, op=op, arguments=sent)

    async def tool(self, name: str, connection: str, session: str = "", **arguments: Any) -> None:
        """One tool called over the MCP connection `connection`, which declares `session`."""
        params: dict[str, Any] = {"name": name, "arguments": arguments}
        if session:
            params["_meta"] = {"loom": {"conversation_id": session}}
        r = await self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
            headers={
                "Authorization": f"Bearer {self.ana}",
                "Accept": "application/json, text/event-stream",
                "Mcp-Session-Id": connection,
            },
            timeout=60,
        )
        assert r.status_code == 200 and not r.json()["result"].get("isError"), r.text[:500]

    def connection_run(self, connection: str) -> str:
        return session_run_id(self.org, ANA, connection)

    async def spent(self, usd: float, *, minutes_ago: float = 1, **row: Any) -> None:
        """A background pass's ledger row."""
        fields: dict[str, Any] = {
            "ts": datetime.now(UTC) - timedelta(minutes=minutes_ago),
            "org": self.org,
            "namespace": TEAM,
            "operation": "worker.embedding",
            "kind": "worker",
            "session_id": "-",
            "run_id": "-",
            "input_tokens": 0,
            "embedding_tokens": 100,
            "upstream_cost_usd": usd,
            "args": {"split": "estimated"},
        }
        await get_client().insert("loom.agent_events", [fields | row])

    async def landed(self) -> None:
        """Every row the calls so far left is readable in ClickHouse."""
        if pg.enabled():
            committed = await pg_memory.generation(self.org, TEAM)
            await pg_admission.wait_searchable(self.org, TEAM, committed)
        await _in_process.drain()
        await read_batch._send_queued()
        await usage.drain()
        await get_emitter().flush_now()
        await get_client().execute("SYSTEM FLUSH ASYNC INSERT QUEUE")

    async def receipt(self, *, token: str = "", **body: Any) -> dict[str, Any]:
        await self.landed()
        return await self.post("session.receipt", {"session_id": S, **body}, token=token)

    async def facts(self) -> None:
        for key, text in FACTS.items():
            await self.team("memory.set", memory_key=key, value=text, memory_type="semantic")
        # A run's close credits the memories ClickHouse holds.
        await self.landed()


@pytest_asyncio.fixture
async def desk(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> AsyncIterator[Desk]:
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _migration: True)
    async with _in_process.served(monkeypatch) as client:
        made = Desk(client, mint_test_token)
        await made.post(
            "namespace.register", {"namespace": TEAM, "owner_email": ""}, token=made.boss
        )
        yield made


def items(receipt: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for read in receipt["reads"] for item in read["items"]]


async def test_the_receipt_adds_up(desk: Desk) -> None:
    await desk.facts()
    run = {"run_id": "R", "session_id": S, "goal": "raise the retry limit"}
    await desk.team("run.begin", **run, metadata={"plugin_version": "2.0"})
    # A hook's recall, then the agent's own search and get over MCP.
    recalled = await desk.post(
        "memory.search",
        {"namespace": TEAM, "agent": "dev", "query": FACTS["retry-limit"]},
        conversation_id=S,
        run_id="R",
        hook_event="UserPromptSubmit",
        recall_trigger="first_prompt",
        recall_cause="never shown",
    )
    await desk.mcp("memory.get", "c-1", S, memory_key="ledger-freeze")
    turns = [
        {
            "message_id": f"m{n}",
            "model": "claude-opus-5-5",
            "input_tokens": 1000,
            "cache_read_tokens": 500,
            "output_tokens": 100,
            "turn_at": (datetime.now(UTC) - timedelta(seconds=5 - n)).isoformat(),
        }
        for n in range(2)
    ]
    priced = await desk.team("cost.record_turns", session_id=S, consumer="claude-code", turns=turns)
    assert priced["cost_usd"] > 0
    await desk.spent(0.03, session_id=S)
    await desk.team(
        "run.complete",
        run_id="R",
        session_id=S,
        status="completed",
        memories_used=["retry-limit"],
        metadata={
            "plugin_version": "2.0",
            "subagents": 0,
            "recall_gate": {"v": 1, "since": 1, "silent": {"same_topic": 9, "limit": 1}},
        },
    )

    got = await desk.receipt()
    cost = got["cost"]
    lines = [cost["agent_model"], cost["loom_requests"], cost["loom_background"]]
    assert cost["agent_model"]["usd"] == priced["cost_usd"]
    assert (cost["agent_model"]["input_tokens"], cost["agent_model"]["output_tokens"]) == (
        3000,
        200,
    )
    assert (lines[2]["usd"], lines[2]["embedding_tokens"], lines[2]["estimated"]) == (
        0.03,
        100,
        True,
    )
    assert cost["total"]["usd"] == round(sum(line["usd"] for line in lines), 6)
    assert cost["partial"] == []

    by_op = {read["operation"]: read for read in got["reads"]}
    search, get = by_op["memory.search"], by_op["memory.get"]
    assert (search["trigger"], search["cause"]) == ("first_prompt", "")
    # An answer's memories are listed by key: a receipt holds no rank.
    assert [i["memory_key"] for i in search["items"]] == sorted(
        hit["memory_key"] for hit in recalled["results"]
    )
    assert (get["trigger"], [i["memory_key"] for i in get["items"]]) == (
        "agent_search",
        ["ledger-freeze"],
    )
    assert {i["since"] for i in items(got)} == {"current"}
    assert [i["memory_key"] for i in items(got) if i["used"]] == ["retry-limit"]
    totals = got["totals"]
    assert totals["memories"] == len(items(got)) == len(recalled["results"]) + 1
    parts = ("used", "likely_used", "misled", "no_signal")
    assert sum(totals[part] for part in parts) == totals["memories"]
    assert (got["silent"], got["silent_known"]) == (
        {"total": 10, "by_reason": {"same_topic": 9, "limit": 1}},
        True,
    )
    assert (got["own"], got["running"], got["empty_reason"]) == (True, False, "")
    assert got["coverage"]["truncated"] is got["coverage"]["starts_before"] is False
    # By its run, and in the list with the same count.
    by_run = await desk.receipt(session_id="-", run_id="R")
    assert (by_run["session_id"], by_run["totals"]) == (S, totals)
    listed = (await desk.post("session.list", {}))["sessions"]
    assert [(s["session_id"], s["own"], s["memories_served"]) for s in listed] == [
        (S, True, totals["memories"])
    ]


async def test_session_receipt_out_of_reach_answers_as_missing(desk: Desk) -> None:
    await desk.facts()
    await desk.team("run.begin", run_id="R", session_id=S, goal="g")
    await desk.team("memory.get", memory_key="retry-limit")
    assert (await desk.receipt())["own"] is True
    outsiders = [*desk.outsiders(), desk.person("ci@loom.test", "writer")]
    _, carl, grader = outsiders
    # A look at Ana's run or session, and a verdict on it, is a call of the caller's own that
    # names it.
    for look in ("run.get", "run.reliance", "memory.search_trace_log"):
        await desk.post(look, {"namespace": TEAM, "run_id": "R"}, token=carl)
    thread = {"namespace": TEAM, "agent": "*", "thread_id": "t", "run_id": "R"}
    await desk.post("conversation.list", thread, token=carl)
    hour_ago = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    filtered: dict[str, dict[str, Any]] = {
        "memory.changes": {"since": hour_ago},
        "memory.digests": {"agent": "*"},
        "memory.export_evidence": {},
        "namespace.inventory": {},
        "run.list": {},
    }
    for session in (S, "none"):
        for look, body in filtered.items():
            await desk.post(look, {"namespace": TEAM, "session_id": session, **body}, token=carl)
    grade = {"namespace": TEAM, "session_id": S, "grade": "pass"}
    await desk.post("run.grade", grade, token=grader)
    await desk.post("run.retract_credit", {"namespace": TEAM, "run_id": "R"}, token=grader)
    for token in outsiders:
        missing = await desk.receipt(token=token, session_id="none")
        assert missing["empty_reason"] == "no_such_session"
        assert await desk.receipt(token=token) == {**missing, "session_id": S}
        by_run = await desk.receipt(token=token, session_id="-", run_id="R")
        assert by_run == await desk.receipt(token=token, session_id="-", run_id="none")


async def test_session_list_out_of_reach_answers_as_missing(desk: Desk) -> None:
    await desk.team("run.begin", run_id="R", session_id=S, goal="g")
    await desk.landed()
    assert [s["session_id"] for s in (await desk.post("session.list", {}))["sessions"]] == [S]
    for token in desk.outsiders():
        missing = await desk.post("session.list", {"namespace": "none"}, token=token)
        for body in ({}, {"namespace": TEAM}):
            assert await desk.post("session.list", body, token=token) == missing
        assert missing["sessions"] == []


async def test_an_mcp_save_without_a_session_is_billed_to_it(desk: Desk) -> None:
    """A client that declares its session on some calls of a connection: the background work
    of a save that declared none names the connection's run alone."""
    await desk.mcp("memory.get", "c-1", S, memory_key="none")
    await desk.mcp("memory.set", "c-1", memory_key="k", value="v", memory_type="semantic")
    await desk.spent(0.25, run_id=desk.connection_run("c-1"))
    await desk.spent(0.5, run_id=desk.connection_run("c-other"))
    got = await desk.receipt()
    assert got["cost"]["loom_background"]["usd"] == 0.25
    assert "shared_connection" not in got["cost"]["partial"]


async def test_two_sessions_on_one_connection_stay_apart(desk: Desk) -> None:
    for session in (S, "sess-two"):
        await desk.mcp("memory.get", "c-1", session, memory_key="none")
    await desk.spent(0.25, run_id=desk.connection_run("c-1"))
    await desk.spent(0.5, run_id=desk.connection_run("c-1"), session_id=S)
    mine = await desk.receipt()
    theirs = await desk.receipt(session_id="sess-two")
    assert mine["cost"]["loom_background"]["usd"] == 0.5
    assert theirs["cost"]["loom_background"]["usd"] == 0
    assert "shared_connection" in mine["cost"]["partial"]
    assert "shared_connection" in theirs["cost"]["partial"]


async def test_a_moved_run_leaves_its_old_session(desk: Desk) -> None:
    await desk.team("run.begin", run_id="R", session_id=S, goal="g")
    await desk.post(
        "run.begin",
        {"namespace": TEAM, "agent": "dev", "run_id": "R", "session_id": "sess-two", "goal": "g"},
        conversation_id="sess-two",
    )
    await desk.spent(0.25, run_id="R")
    before = await desk.receipt()
    after = await desk.receipt(session_id="sess-two")
    assert before["cost"]["loom_background"]["usd"] == 0
    assert after["cost"]["loom_background"]["usd"] == 0.25


async def test_rows_named_by_run_only_count_once(desk: Desk) -> None:
    await desk.facts()
    await desk.team("run.begin", run_id="R", session_id=S, goal="g")
    # The hook names the session and the run, the SDK the run alone, the worker either.
    ask = {"namespace": TEAM, "agent": "dev", "memory_key": "retry-limit", "run_id": "R"}
    await desk.post("memory.get", ask, conversation_id=S)
    await desk.post("memory.get", ask)
    await desk.spent(0.25, run_id="R")
    await desk.spent(0.5, run_id="R", session_id=S)
    got = await desk.receipt()
    assert got["cost"]["loom_background"]["usd"] == 0.75
    assert (got["totals"]["reads"], got["totals"]["memories"]) == (2, 2)
    # The list counts what names the session, as its field says.
    listed = (await desk.post("session.list", {}))["sessions"]
    assert [s["memories_served"] for s in listed] == [1]


async def test_a_long_session_is_whole(desk: Desk) -> None:
    """A session begun 40 days ago is read from its start, past the 30 days a read covers by
    itself, and one with more servings than are listed says that it is cut."""
    await desk.team("run.begin", run_id="R", session_id=S, goal="g")
    await desk.landed()
    ch = get_client()
    begun = datetime.now(UTC) - timedelta(days=40)
    (row,) = await ch.query_all(
        "SELECT * FROM loom.agent_runs FINAL WHERE org = {org:String} AND run_id = 'R'",
        params={"org": desk.org},
    )
    await ch.insert(
        "loom.agent_runs", [{**row, "started_at": begun, "version": row["version"] + 1}]
    )
    await desk.spent(0.25, minutes_ago=40 * 24 * 60 - 1, session_id=S)
    served = [
        {
            "ts": begun + timedelta(minutes=n % 600),
            "org": desk.org,
            "namespace": TEAM,
            "kind": "memory",
            "item_key": f"k{n}",
            "version": 1,
            "operation": "memory.search",
            "request_id": f"r{n}",
            "actor": ANA,
            "session_id": S,
        }
        for n in range(5_100)
    ]
    await ch.insert("loom.read_receipts", served)
    got = await desk.receipt(limit=1000)
    assert got["cost"]["loom_background"]["usd"] == 0.25
    assert (got["totals"]["memories"], got["coverage"]["truncated"]) == (5_000, True)
    assert got["coverage"]["starts_before"] is False
    seen = [read["request_id"] for read in got["reads"]]
    while got["next_cursor"]:
        got = await desk.receipt(limit=1000, cursor=got["next_cursor"])
        seen += [read["request_id"] for read in got["reads"]]
    assert len(seen) == len(set(seen)) == 5_000


async def test_a_person_sees_what_a_personal_token_did(desk: Desk) -> None:
    # A personal token reads through its person's grants.
    await grant_rows(get_client(), [grant_row(desk.org, TEAM, ANA, "writer")])
    subject = f"sa:laptop-{desk.org}"
    made = Delegated(
        org=desk.org,
        namespaces=[TEAM],
        roles=["writer"],
        ns_roles=None,
        write_namespaces=None,
        read_scope="namespace",
        read_user_id="",
        ttl_seconds=600,
        parents=[],
        parent_subjects=[],
        parent_iats=[],
        creator=ANA,
        is_service_account=True,
    )
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    # Made as another spelling of the person: a subject is one person in any case.
    await save_token("laptop", subject, made, created_by=ANA.upper(), now=now, personal=True)
    laptop = mint_token(
        subject, desk.org, [TEAM], ["writer"], creator=ANA, reads_as_creator=True, ttl_seconds=600
    )
    await desk.facts()
    ask = {"namespace": TEAM, "agent": "dev", "memory_key": "retry-limit"}
    begun = {"namespace": TEAM, "agent": "dev", "run_id": "T", "session_id": "laptop", "goal": "g"}
    await desk.post("run.begin", begun, token=laptop, conversation_id="laptop")
    await desk.post("memory.get", ask, token=laptop, conversation_id="laptop")
    got = await desk.receipt(session_id="laptop")
    assert (got["own"], [i["memory_key"] for i in items(got)]) == (True, ["retry-limit"])
    # The token reads its person's other sessions too, and nobody else any of them.
    assert (await desk.receipt(token=laptop))["own"] is True
    listed = (await desk.post("session.list", {}, token=desk.ana))["sessions"]
    assert [s["session_id"] for s in listed] == ["laptop"]


async def test_a_changed_and_a_deleted_memory(desk: Desk) -> None:
    await desk.facts()
    for key in FACTS:
        await desk.team("memory.get", memory_key=key)
    got = await desk.receipt()
    assert {i["memory_key"]: i["since"] for i in items(got)} == dict.fromkeys(FACTS, "current")
    await desk.team("memory.set", memory_key="retry-limit", value="The limit is six attempts now")
    await desk.team("memory.delete", memory_key="ledger-freeze")
    # Straight after the change, with no wait for ClickHouse: another window, no cached page.
    got = await desk.post("session.receipt", {"session_id": S, "since_hours": 2})
    assert {i["memory_key"]: i["since"] for i in items(got)} == {
        "retry-limit": "changed",
        "ledger-freeze": "deleted",
    }
    # A history serves every version of its key in one answer: one serving, at the newest.
    await desk.team("memory.history", memory_key="retry-limit")
    got = await desk.receipt(since_hours=3)
    [history] = [read for read in got["reads"] if read["operation"] == "memory.history"]
    assert [(i["memory_key"], i["since"]) for i in history["items"]] == [("retry-limit", "current")]


async def test_list_finds_this_checkouts_session(desk: Desk) -> None:
    repo = "https://github.com/acme/app"
    for n, (where, branch) in enumerate(
        [(repo, "feat/oauth"), (repo, "main"), ("https://github.com/acme/web", "feat/oauth")]
    ):
        begun = {"run_id": f"R{n}", "session_id": f"s{n}", "goal": "g"}
        await desk.team("run.begin", **begun, repo=where, branch=branch)
    await desk.landed()

    async def listed(*, token: str = "", **body: Any) -> list[str]:
        out = await desk.post("session.list", body, token=token)
        return [s["session_id"] for s in out["sessions"]]

    assert await listed(repo=repo, branch="feat/oauth") == ["s0"]
    assert await listed(repo="git@github.com:acme/app.git") == ["s1", "s0"]
    assert await listed() == ["s2", "s1", "s0"]
    # A reference that names no repository lists none, never every session.
    assert await listed(repo="/home/ana/app") == []
    first = await desk.post("session.list", {"limit": 2})
    second = await desk.post("session.list", {"limit": 2, "cursor": first["next_cursor"]})
    paged = [s["session_id"] for s in (*first["sessions"], *second["sessions"])]
    assert (paged, second["next_cursor"]) == (["s2", "s1", "s0"], "")
    assert (first["sessions"][0]["repo"], first["sessions"][0]["branch"]) == (
        "acme/web",
        "feat/oauth",
    )
    # An admin's own list holds its own sessions; the team's, everyone's.
    assert await listed(token=desk.boss) == []
    assert await listed(token=desk.boss, namespace=TEAM) == ["s2", "s1", "s0"]
