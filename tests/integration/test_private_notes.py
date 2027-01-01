"""A person's private note about a team, over HTTP and MCP on a server that requires a token:
`memory.set` with `private: true` stores it in the person's own namespace, and
`memory.move_to_team` gives it to the team. Whatever a call answers, the team's namespace
holds no row of it until a move landed: every table is counted, the call ledger and the audit
log included.

The real operations, gates and handlers, served in this process (`_in_process.served`). Runs
under both authorities (the `integration-postgres` job names the file). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Any

import httpx
import pytest
import pytest_asyncio

import server.memory.store as memory_repo
from server.auth.jwt import mint_token
from server.core import pg
from server.core.ch import get_client
from server.core.diagnostics import private_work
from server.identity.app import policy_gate
from server.memory.app import move_to_team, pg_admission, private_notes
from server.memory.store import MemoryRow, build_memory_version_row, pg_memory
from server.memory.store.rows import version_over
from server.observability import audit, budgets, events_stream
from server.observability.events import get_emitter
from server.settings import settings
from tests.integration import _in_process
from tests.integration._resources import past_admission_contention, seed_namespaces, unique_org

TEAM, HOME, ANN = "payments", "personal-ann", "ann@loom.test"
KEY = "retry-limit"
TEXT = "Always use 2-space indentation"
# Close enough to TEXT for the conflict check at the threshold `team` sets.
CLOSE = f"{TEXT} in every file"
# When a memory that no read serves any more ended.
ENDED = datetime(2020, 1, 1)


class _Team:
    """`ann` calls as a person, `bot` as a service account; `bob` runs the team's namespace,
    the only one his token reaches."""

    def __init__(self, client: httpx.AsyncClient, mint: Callable[..., str]) -> None:
        self.http, self.org = client, unique_org("private-notes")
        self.tokens = {
            "ann": mint(org=self.org, subject=ANN, is_service_account=False),
            "bot": mint(org=self.org, subject="release-bot"),
            "bob": mint(
                org=self.org,
                subject="bob@loom.test",
                roles=["admin"],
                namespaces=[TEAM],
                is_service_account=False,
            ),
            # A restricted team opens to a token that names it.
            "ann-named": mint(
                org=self.org, subject=ANN, namespaces=[TEAM, HOME], is_service_account=False
            ),
            # Ann's personal token, created for the team's namespace alone.
            "tool": mint_token(
                "pat:ann",
                self.org,
                [TEAM],
                ["writer"],
                creator=ANN,
                reads_as_creator=True,
                ttl_seconds=600,
            ),
        }

    async def post(self, who: str, op: str, **body: Any) -> httpx.Response:
        return await past_admission_contention(
            lambda: self.http.post(
                f"/v1/{op}",
                json={"org": self.org, "namespace": TEAM, **body},
                headers={"Authorization": f"Bearer {self.tokens[who]}"},
                timeout=60,
            )
        )

    async def ok(self, who: str, op: str, **body: Any) -> dict[str, Any]:
        r = await self.post(who, op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        return dict(r.json())

    async def refused(
        self, who: str, op: str, status: int, code: str, **body: Any
    ) -> dict[str, Any]:
        r = await self.post(who, op, **body)
        detail = r.json().get("detail", {})
        assert (r.status_code, detail.get("code")) == (status, code), r.text[:500]
        return dict(detail)

    async def mcp(self, *calls: tuple[str, dict[str, Any]], who: str = "ann") -> list[Any]:
        """The replies of one batch of `loom_op` calls."""
        batch = [
            {
                "jsonrpc": "2.0",
                "id": i,
                "method": "tools/call",
                "params": {
                    "name": "loom_op",
                    "arguments": {"op": op, "arguments": {"org": self.org, **arguments}},
                },
            }
            for i, (op, arguments) in enumerate(calls)
        ]
        r = await self.http.post(
            "/mcp",
            json=batch,
            headers={
                "Authorization": f"Bearer {self.tokens[who]}",
                "Accept": "application/json, text/event-stream",
            },
            timeout=60,
        )
        assert r.status_code == 200, r.text[:500]
        return list(r.json())

    async def note(self, who: str = "ann", **more: Any) -> dict[str, Any]:
        return await self.ok(who, "memory.set", **_note(**more))

    async def head(
        self, namespace: str, key: str = KEY, *, agent: str = "helper", session: str = "-"
    ) -> MemoryRow:
        """The row of `key` as the authority holds it, a deleted one too."""
        at = (self.org, namespace, agent, "-", session, key)
        rows = await memory_repo.memory_rows_by_identity_keys(
            [at], ch=get_client(), sequential=True, include_tombstoned=True
        )
        return rows[at]

    async def turn(self, namespace: str, key: str, *, agent: str = "b", **columns: Any) -> None:
        """Write `columns` over the memory, as a resolver or a reviewer does."""
        head = await self.head(namespace, key, agent=agent)
        row = build_memory_version_row(head, version=version_over(head), **columns)
        await memory_repo.insert_versions_over_heads([row], [head], ch=get_client())

    async def newest_wins(self) -> None:
        await self.ok(
            "bob",
            "namespace.register",
            owner_email="",
            conflict_threshold=0.5,
            default_conflict_policy="newest_wins",
        )

    async def landed(self, namespace: str) -> None:
        """Wait until ClickHouse has every memory `namespace` committed in Postgres. The
        lanes of a busy server can take longer than a request would wait."""
        if pg.enabled():
            committed = await pg_memory.generation(self.org, namespace)
            deadline = time.monotonic() + 60
            await pg_admission.wait_searchable(self.org, namespace, committed, deadline=deadline)

    async def held(self, namespace: str = TEAM) -> dict[str, int]:
        """How many rows each table holds for `namespace`, once every write has landed."""
        ch = get_client()
        await self.landed(namespace)
        await _in_process.drain()
        await get_emitter().flush_now()
        await audit.drain()
        await events_stream.flush_now()
        await ch.execute("SYSTEM FLUSH ASYNC INSERT QUEUE")
        tables = await ch.query_all(
            "SELECT table FROM system.columns WHERE database = 'loom' AND table IN (SELECT name "
            "FROM system.tables WHERE database = 'loom' AND engine LIKE '%MergeTree%') "
            "GROUP BY table HAVING countIf(name IN ('org', 'namespace')) = 2"
        )
        assert len(tables) > 50
        counts = " UNION ALL ".join(
            f"SELECT '{t['table']}' AS t, count() AS n FROM loom.{t['table']}"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            for t in tables
        )
        # No server's statement (`_moved_tables`): it names the tables moved to Postgres too.
        with private_work():
            rows = await ch.query_all(counts, params={"org": self.org, "ns": namespace})
        held = {str(r["t"]): int(r["n"]) for r in rows}
        # Advice computed from the namespace for every reader, stored in the background by
        # whichever pack asks first: no save of the caller's.
        held.pop("stored_advice", None)
        if pg.enabled():
            sql = "SELECT count(*) FROM loom.memory_current WHERE org = $1 AND namespace = $2"
            held["memory_current"] = await pg.fetchval(sql, self.org, namespace)
        return {table: n for table, n in held.items() if n}


def _note(**more: Any) -> dict[str, Any]:
    return {
        "agent": "helper",
        "memory_key": KEY,
        "value": TEXT,
        "memory_type": "semantic",
        "private": True,
        **more,
    }


@pytest_asyncio.fixture
async def team(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Callable[..., str]
) -> AsyncIterator[_Team]:
    async with _in_process.served(monkeypatch) as client:
        made = _Team(client, mint_test_token)
        await made.ok("bob", "namespace.register", owner_email="", conflict_threshold=0.5)
        yield made


async def test_saved_in_the_home_and_absent_from_the_team(team: _Team) -> None:
    before = await team.held()
    out = await team.note()
    assert (out["namespace"], out["private"], out["private_to"]) == (HOME, True, TEAM)
    assert out["next"].startswith(private_notes.SAVED)
    row = await team.head(HOME)
    assert (row.tags, row.actor) == ([f"private-to:{TEAM}"], f"human:{ANN}")
    # Over MCP, beside a call the batch files where it belongs.
    saved, searched = await team.mcp(
        ("memory.set", {**_note(memory_key="over-mcp"), "namespace": TEAM}),
        ("memory.get", {"namespace": HOME, "agent": "helper", "memory_key": "over-mcp"}),
    )
    assert saved["result"]["structuredContent"]["private_to"] == TEAM
    assert searched["result"]["structuredContent"]["found"] is True
    assert await team.held() == before
    seen = await team.ok("bob", "memory.search", query=TEXT)
    assert seen["results"] == []
    plain = await team.ok("ann", "memory.set", **_note(private=False, memory_key="shared"))
    assert not {"private", "private_to", "recorded_conversation_note"} & plain.keys()


async def test_no_ledger_or_audit_row_in_the_team(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A save, a refused save and a refused move, over both transports: the rows are in the
    home, or name no namespace. Every call is over its budget, so the save leaves the row of
    that too."""
    monkeypatch.setattr(budgets, "judged_budget_ms", lambda *_: 0)
    before = await team.held()
    await team.note(value="The staging rule")
    await team.refused("bot", "memory.set", 403, "PRIVATE_UNAVAILABLE", **_note())
    await team.refused("ann", "memory.move_to_team", 404, "RESOURCE_NOT_FOUND", memory_key="none")
    await team.refused("bot", "memory.move_to_team", 404, "RESOURCE_NOT_FOUND", memory_key=KEY)
    # A misspelled argument, refused before any gate reads the call.
    await team.refused("ann", "memory.set", 422, "UNKNOWN_ARGUMENT", **_note(tag=["a"]))
    moving = {"memory_key": KEY, "newkey": "k"}
    await team.refused("ann", "memory.move_to_team", 422, "UNKNOWN_ARGUMENT", **moving)
    asked = {**_note(), "namespace": TEAM}
    (refused, moved) = await team.mcp(
        ("memory.set", asked),
        ("memory.move_to_team", {"namespace": TEAM, "memory_key": KEY}),
        who="bot",
    )
    assert refused["result"]["structuredContent"]["code"] == "PRIVATE_UNAVAILABLE"
    assert moved["result"]["structuredContent"]["code"] == "RESOURCE_NOT_FOUND"
    assert await team.held() == before
    assert {"agent_events", "audit_log", "events"} <= (await team.held(HOME)).keys()
    ledger = await get_client().query_all(
        "SELECT operation, namespace, count() AS n FROM loom.agent_events WHERE org = {org:String}"
        " AND operation IN ('memory.set', 'memory.move_to_team') GROUP BY ALL ORDER BY ALL",
        params={"org": team.org},
    )
    assert [(r["operation"], r["namespace"], r["n"]) for r in ledger] == [
        ("memory.move_to_team", "-", 3),
        ("memory.move_to_team", HOME, 1),
        ("memory.set", "-", 3),
        ("memory.set", HOME, 1),
    ]
    # A move that lands names the team, which holds its memory and not the call's budget row.
    await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    assert (await team.held()).get("events") == before.get("events")


async def test_a_refused_move_shows_in_no_ledger_of_a_guarded_team(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A team that is restricted and has a history rule for the move: the rule's decision and
    the access are filed apart, and the access row names the team."""
    monkeypatch.setattr(settings, "policy_mode", "shadow")
    await team.ok("bob", "grants.create", subject=ANN, role="writer")
    await team.ok("bob", "namespace.register", owner_email="", classification="restricted")
    read = {"op": "formerly", "within": "1h", "operation": ["memory.get"]}
    rule = {"policy_id": "read-first", "effect": "require", "condition": read}
    await team.ok("bob", "policy.set", **rule, actions=["memory.move_to_team"])
    before = await team.held()
    missing = ("memory.move_to_team", 404, "RESOURCE_NOT_FOUND")
    await team.refused("ann-named", *missing, memory_key=KEY)
    await policy_gate.drain()
    assert await team.held() == before
    rows = await get_client().query_all(
        "SELECT 'decision' AS kind, namespace, '' AS subject FROM loom.policy_decisions"
        " WHERE org = {org:String} UNION ALL SELECT 'access', namespace, toString(subject)"
        " FROM loom.audit_log WHERE org = {org:String} AND namespace != {ns:String}"
        " AND event_type = 'namespace.restricted_access'",
        params={"org": team.org, "ns": TEAM},
    )
    assert sorted((r["kind"], r["namespace"]) for r in rows) == [("access", "-"), ("decision", "-")]
    assert any(TEAM in r["subject"] for r in rows)


async def test_a_private_pin_is_a_pinned_note(team: _Team, monkeypatch: pytest.MonkeyPatch) -> None:
    """memory.pin takes memory.set's input, so its private save goes where a set's does."""
    before = await team.held()
    out = await team.ok("ann", "memory.pin", **_note())
    assert (out["namespace"], out["private_to"], out["pinned"]) == (HOME, TEAM, True)
    assert (await team.head(HOME)).pinned
    an_older_server_answers(monkeypatch)
    refused = await team.refused("ann", "memory.pin", 503, "OVERLOADED", **_note())
    assert refused["reason"] == "rollout_incomplete"
    assert await team.held() == before


async def test_one_idempotency_key_is_one_teams_note(team: _Team) -> None:
    """The save is addressed before its body is hashed, and the hash holds the team."""

    async def send(namespace: str) -> httpx.Response:
        return await team.http.post(
            "/v1/memory.set",
            json={"org": team.org, **_note(), "namespace": namespace},
            headers={"Authorization": f"Bearer {team.tokens['ann']}", "Idempotency-Key": "k-1"},
            timeout=60,
        )

    first = await send(TEAM)
    assert first.status_code == 200, first.text[:500]
    await _in_process.drain()
    assert (await send(TEAM)).json()["version"] == first.json()["version"]
    other = await send("audit")
    assert (other.status_code, other.json()["detail"]["code"]) == (409, "IDEMPOTENT_CONFLICT")


async def test_a_token_that_does_not_reach_the_home_saves_nothing(team: _Team) -> None:
    await team.ok("bob", "grants.create", subject=ANN, role="writer")
    before = await team.held()
    refused = await team.refused("bot", "memory.set", 403, "PRIVATE_UNAVAILABLE", **_note())
    assert refused["why"] == "no_person" and "loom login" in refused["message"]
    refused = await team.refused("tool", "memory.set", 403, "PRIVATE_UNAVAILABLE", **_note())
    assert refused["why"] == "no_reach" and f"--namespace {HOME}" in refused["message"]
    assert not any(t.startswith("memory") for t in await team.held(HOME))
    assert await team.held() == before


def an_older_server_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def behind(_migration: int) -> bool:
        return False

    monkeypatch.setattr(private_notes, "fleet_at_cached", behind)


async def test_an_update_answers_before_the_gate(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a server that keeps no private note may answer, the save is refused on both
    transports, whoever asks and whatever they may read, and nothing is written."""
    an_older_server_answers(monkeypatch)
    before = await team.held()
    for who, named in (("ann", TEAM), ("bot", TEAM), ("tool", "audit")):
        asked = _note(namespace=named)
        refused = await team.refused(who, "memory.set", 503, "OVERLOADED", **asked)
        assert refused["reason"] == "rollout_incomplete"
        assert refused["message"].startswith("Not saved. ")
    (reply,) = await team.mcp(("memory.set", {**_note(), "namespace": TEAM}))
    assert reply["error"]["data"]["reason"] == "rollout_incomplete"
    assert await team.held() == before and await team.held(HOME) == {}


async def test_a_save_that_names_no_team_is_refused(team: _Team) -> None:
    for body in ({"namespace": ""}, {"namespace": "-"}, {"private": "maybe"}):
        r = await team.post("ann", "memory.set", **{**_note(), **body})
        assert r.status_code in (403, 422), r.text[:300]
    (reply,) = await team.mcp(("memory.set", {**_note(), "private": "maybe", "namespace": TEAM}))
    assert "error" in reply or reply["result"]["isError"]
    assert await team.held(HOME) == {}
    assert "agent_events" not in await team.held()
    await team.refused(
        "ann", "memory.set", 422, "VALIDATION_FAILED", **_note(namespace="*")
    )  # as every save


async def test_key_in_use(team: _Team) -> None:
    """A memory of the home's own, or another team's note, keeps its key; the note itself is
    revised, whatever agent asks."""
    await team.note()
    await team.note(value=CLOSE, agent="other")
    assert (await team.head(HOME)).value == CLOSE  # under the agent that wrote it
    await team.refused("ann", "memory.set", 409, "KEY_IN_USE", **_note(namespace="audit"))
    await team.ok("ann", "memory.set", **_note(private=False, namespace=HOME, memory_key="own"))
    refused = await team.refused("ann", "memory.set", 409, "KEY_IN_USE", **_note(memory_key="own"))
    assert refused["message"].endswith("tell the user.")


async def test_a_private_save_about_the_home_leaves_a_note_its_team(team: _Team) -> None:
    await team.note()
    await team.note(namespace=HOME, value="Tabs")
    row = await team.head(HOME)
    assert (row.value, row.tags) == ("Tabs", [f"private-to:{TEAM}"])


async def test_a_plain_save_over_a_note_meets_the_pins_of_its_own_scope(team: _Team) -> None:
    """Another agent's pinned memory of the home, under the same key, is no pin of the note."""
    at = {"namespace": HOME, "agent": "helper"}
    await team.note()
    await team.ok("ann", "memory.pin", **_note(private=False, value="Tabs", **{**at, "agent": "b"}))
    await team.ok("ann", "memory.set", **_note(private=False, value="Two spaces", **at))
    assert (await team.head(HOME)).value == "Two spaces"
    entry = {"memory_key": KEY, "value": "Four spaces", "memory_type": "semantic"}
    batch = await team.ok("ann", "memory.bulk_set", **at, entries=[entry])
    row = await team.head(HOME)
    assert (batch["skipped_pinned"], row.value) == ([], "Four spaces")
    assert row.tags == [f"private-to:{TEAM}"]


async def test_a_note_is_judged_beside_its_own_teams_notes_only(team: _Team) -> None:
    """The same text as a memory of the home is no duplicate of it, and notes of two teams
    that contradict each other are both served."""
    judged = {"wait_for_verdict": True}
    own = _note(private=False, namespace=HOME, memory_key="own")
    await team.ok("ann", "memory.set", **own, **judged)
    at = {"namespace": HOME, "owner_email": ANN, "conflict_threshold": 0.5}
    await team.ok("ann", "namespace.register", **at)
    same = await team.note(memory_key="for-payments", **judged)
    other = await team.note(memory_key="for-audit", value=CLOSE, namespace="audit", **judged)
    assert (same["conflict_verdict"], other["conflict_verdict"]) == ("clear", "clear")
    for key in ("own", "for-payments", "for-audit"):
        assert (await team.head(HOME, key)).status == "active"
    beside = await team.note(memory_key="also-payments", value=CLOSE, **judged)
    assert beside["conflict_verdict"] == "conflict"


async def test_a_renamed_note_keeps_its_team_and_a_copy_has_no_tag(team: _Team) -> None:
    await team.note()
    at = {"namespace": HOME, "agent": "helper"}
    await team.ok("ann", "memory.move", **at, from_key=KEY, to_key="renamed")
    assert f"private-to:{TEAM}" in (await team.head(HOME, "renamed")).tags
    copied = await team.post(
        "ann",
        "memory.copy_to",
        from_org=team.org,
        from_namespace=HOME,
        from_agent="helper",
        memory_key="renamed",
        to_namespace="elsewhere",
    )
    # 503 with `committed` under the Postgres authority: its ClickHouse rows follow.
    assert copied.status_code == 200 or copied.json()["detail"]["committed"], copied.text[:300]
    assert (await team.head("elsewhere", "renamed", agent="-")).tags == []


async def test_a_rename_onto_a_note_keeps_what_the_renamed_memory_is(team: _Team) -> None:
    """A plain memory stays plain and another team's note stays that team's, on the key of a
    note about this team."""
    at = {"namespace": HOME, "agent": "helper"}
    await team.ok("ann", "memory.set", **_note(private=False, memory_key="plain", namespace=HOME))
    await team.note(memory_key="other", value="Deploy on Mondays", namespace="audit")
    for key, tags in (("plain", []), ("other", ["private-to:audit"])):
        await team.note(memory_key=f"onto-{key}", value=f"The {key} staging rule")
        await team.ok("ann", "memory.move", **at, from_key=key, to_key=f"onto-{key}")
        assert (await team.head(HOME, f"onto-{key}")).tags == tags


async def test_a_note_for_this_session_is_kept_to_it(team: _Team) -> None:
    out = await team.note(only_for="session", session_id="S-1", user_id="ann")
    row = await team.head(HOME)
    assert out["private"]
    assert row.tags == ["scope:session", "lineage:s-1", f"private-to:{TEAM}"]


async def test_the_home_is_the_oldest_namespace_the_person_owns(
    team: _Team, ch_client: Any
) -> None:
    """Of two, the older; the team namespaces the person owns, more than one read returns and
    older than both, are no home."""
    created = [*((f"team-{i}", 1) for i in range(21)), ("personal-ann-new", 3), (HOME, 2)]
    at = {"org": team.org, "owner_email": ANN.title()}
    seed_namespaces(
        ch_client,
        [{**at, "namespace": ns, "created_at": datetime(2026, 1, day)} for ns, day in created],
    )
    assert await private_notes.home_of(team.org, ANN) == HOME


async def test_a_move_keeps_the_author_and_the_dates(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[tuple[str, str, str]] = []

    async def announce(changes: list[tuple[str, Any]]) -> bool:
        told.extend((event, c["namespace"], c["memory_key"]) for event, c in changes)
        return False

    monkeypatch.setattr(move_to_team.webhooks, "announce", announce)
    await team.note(tags=["billing"], ttl_seconds=86_400, on_expire="demote")
    note = await team.head(HOME)
    moved = await team.ok("ann", "memory.move_to_team", memory_key=KEY, new_key="indentation")
    row = await team.head(TEAM, "indentation")
    assert moved == {
        "moved": True,
        "already_there": False,
        "version": row.version,
        "memory_key": "indentation",
    }
    kept = ("actor", "agent", "source_class", "created_at", "updated_at", "expires_at")
    kept += ("on_expire", "value")
    assert {c: getattr(row, c) for c in kept} == {c: getattr(note, c) for c in kept}
    assert (row.tags, row.status, row.tombstoned_at) == (["billing"], "active", None)
    retired = await team.head(HOME)
    assert retired.tombstoned_at is not None and retired.expire_reason == "moved_to_team"
    assert retired.duplicate_of == row.memory_id
    assert told[-2:] == [
        ("memory.written", TEAM, "indentation"),
        ("memory.tombstoned", HOME, KEY),
    ]
    found = await team.ok("bob", "memory.search", query=TEXT)
    assert [h["memory_key"] for h in found["results"]] == ["indentation"]
    # The move's own audit row is the person's; the team's names its new memory only.
    await team.held()
    logged = await get_client().query_all(
        "SELECT namespace, subject FROM loom.audit_log WHERE org = {org:String}"
        " AND event_type = 'memory.move_to_team' ORDER BY namespace",
        params={"org": team.org},
    )
    assert TEAM in {r["namespace"] for r in logged}
    assert not [r for r in logged if r["namespace"] == TEAM and KEY in str(r["subject"])]


@pytest.mark.parametrize(
    ("line", "kept"),
    [
        ({"only_for": "session", "session_id": "S-1"}, []),
        (
            {"tags": ["scope:branch", "branch:x", "repo:aaaaaaaaaa"]},
            ["branch:x", "repo:aaaaaaaaaa"],
        ),
        ({"tags": ["scope:person", "person:0123456789abcdef"]}, []),
    ],
    ids=["session", "branch", "person"],
)
async def test_a_moved_note_applies_everywhere(
    team: _Team, line: dict[str, Any], kept: list[str]
) -> None:
    """A teammate who is on no line of the author's is served it, and the team learns no
    session of the author's. The same text kept to that line again finds it in the team."""
    await team.note(**line)
    await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    assert (await team.head(TEAM)).tags == kept
    pack = await team.ok("bob", "context.pack", agent="b", query=TEXT)
    assert TEXT in pack["rendered"]
    await team.note(memory_key="again", **line)
    out = await team.ok("ann", "memory.move_to_team", memory_key="again", new_key=KEY)
    assert out["already_there"]


async def test_a_move_sent_again_answers_the_first(team: _Team) -> None:
    await team.note()
    first = await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    held = await team.held()
    again = await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    assert again == {**first, "already_there": True} and await team.held() == held
    # The team's memory gone, so is what the note became.
    await team.ok("bob", "memory.delete", agent="helper", memory_key=KEY)
    await team.refused("ann", "memory.move_to_team", 404, "RESOURCE_NOT_FOUND", memory_key=KEY)


async def test_a_renamed_note_moves_by_its_new_key(team: _Team) -> None:
    """The redirect at the old key holds the text the note had when it was renamed."""
    await team.note()
    at = {"namespace": HOME, "agent": "helper"}
    await team.ok("ann", "memory.move", **at, from_key=KEY, to_key="renamed")
    await team.note(memory_key="renamed", value="Tabs")
    before = await team.held()
    await team.refused("ann", "memory.move_to_team", 404, "RESOURCE_NOT_FOUND", memory_key=KEY)
    assert await team.held() == before
    await team.ok("ann", "memory.move_to_team", memory_key="renamed")
    assert (await team.head(TEAM, "renamed")).value == "Tabs"


async def test_a_note_restored_and_moved_to_another_key_is_another_memory(team: _Team) -> None:
    await team.note()
    await team.ok("ann", "memory.move_to_team", memory_key=KEY, new_key="first")
    await team.ok("ann", "memory.restore", namespace=HOME, agent="helper", memory_key=KEY)
    await team.note(value="Deploy on Mondays")
    await team.ok("ann", "memory.move_to_team", memory_key=KEY, new_key="second")
    first, second = await team.head(TEAM, "first"), await team.head(TEAM, "second")
    assert (first.value, second.value) == (TEXT, "Deploy on Mondays")
    assert first.memory_id != second.memory_id
    assert (first.expire_reason, second.expire_reason) == ("", "")  # the first move's is its own


async def test_a_failed_conflict_mark_leaves_the_rest_of_the_move_done(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move sent again finds the note retired and finishes nothing, so the steps after the
    insert do not depend on each other."""

    async def fails(*_: Any) -> None:
        raise RuntimeError("no peers read")

    await team.note()
    monkeypatch.setattr(move_to_team, "land_verdict", fails)
    r = await team.post("ann", "memory.move_to_team", memory_key=KEY)
    assert r.status_code == 500
    assert "audit_log" in await team.held()
    live = await get_client().query_all(
        "SELECT namespace FROM loom.memory_embeddings FINAL WHERE org = {org:String}"
        " AND tombstoned_at IS NULL",
        params={"org": team.org},
    )
    assert [r["namespace"] for r in live] == [TEAM]


async def test_a_long_note_is_found_by_its_end_after_the_move(team: _Team) -> None:
    tail = "The zebra gateway needs a quokka certificate."
    await team.note(value="\n".join([*(f"Step {i}: check host {i}." for i in range(400)), tail]))
    await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    await team.held()
    held = await get_client().query_all(
        "SELECT namespace FROM loom.memory_chunks FINAL WHERE org = {org:String}"
        " AND tombstoned_at IS NULL AND content LIKE '%quokka certificate%'",
        params={"org": team.org},
    )
    assert [r["namespace"] for r in held] == [TEAM]
    found = await team.ok("bob", "memory.search", query="zebra gateway quokka certificate")
    assert [h["memory_key"] for h in found["results"]] == [KEY]


async def test_a_reworded_text_becomes_a_duplicate_a_move_sent_again_finds(team: _Team) -> None:
    """The team's own memory answers for the duplicate, which gets no chunks."""
    steps = [f"Check the host {a}{b}." for a in "abcdefgh" for b in "abcdefghijklm"]
    theirs = _note(private=False, memory_key="runbook", agent="b", value=" ".join(steps))
    await team.ok("bob", "memory.set", **theirs)
    chunks = (await team.held())["memory_chunks"]
    await team.note(value=" ".join([*steps[:-2], steps[-1], steps[-2]]))
    first = await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    assert (await team.head(TEAM)).status == "duplicate"
    assert (await team.held())["memory_chunks"] == chunks
    again = await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    assert again == {**first, "already_there": True}


async def test_a_text_the_team_already_holds_retires_the_note(team: _Team) -> None:
    await team.ok("bob", "memory.set", **_note(private=False, agent="b"))
    await team.note()
    out = await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    assert out["already_there"] and out["memory_key"] == KEY
    assert (await team.head(HOME)).expire_reason == "moved_to_team"
    assert (await team.head(TEAM, agent="b")).version == out["version"]


async def test_a_text_the_team_holds_for_another_repository_stands_for_no_note(
    team: _Team,
) -> None:
    """Automatic recall leaves the team's memory out in the note's repository, so the note is
    not retired behind it; under another key both are served."""
    elsewhere = _note(private=False, agent="b", tags=["repo:aaaaaaaaaa"])
    await team.ok("bob", "memory.set", **elsewhere, wait_for_verdict=True)
    await team.note(tags=["repo:bbbbbbbbbb"])
    await team.refused("ann", "memory.move_to_team", 409, "KEY_TAKEN", memory_key=KEY)
    assert (await team.head(HOME)).tombstoned_at is None
    moved = await team.ok("ann", "memory.move_to_team", memory_key=KEY, new_key="here")
    assert not moved["already_there"]
    row, theirs = await team.head(TEAM, "here"), await team.head(TEAM, agent="b")
    assert (row.status, theirs.status) == ("active", "active")
    assert row.tags == ["repo:bbbbbbbbbb"]


async def test_a_redacted_memory_stands_for_no_note(team: _Team) -> None:
    """A redaction keeps the hash of the text it removed."""
    await team.ok("bob", "memory.set", **_note(private=False, agent="b"))
    await team.turn(TEAM, KEY, redacted_at=ENDED)
    await team.note()
    await team.refused("ann", "memory.move_to_team", 409, "KEY_TAKEN", memory_key=KEY)
    assert (await team.head(HOME)).tombstoned_at is None


async def test_a_text_the_team_holds_in_another_scope_stands_for_no_note(team: _Team) -> None:
    """The team is served it on one branch alone, the note in the whole repository."""
    repo = "repo:aaaaaaaaaa"
    on_branch = _note(private=False, agent="b", tags=["scope:branch", "branch:x", repo])
    await team.ok("bob", "memory.set", **on_branch)
    await team.note(tags=[repo])
    await team.refused("ann", "memory.move_to_team", 409, "KEY_TAKEN", memory_key=KEY)
    assert (await team.head(HOME)).tombstoned_at is None


async def test_a_team_memory_that_changes_during_the_move_retires_no_note(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The note is retired only over the very memory that was read, so the move sent again
    after the refusal finds the other text."""
    retire = move_to_team._retire

    async def changed_first(note: MemoryRow, held: MemoryRow) -> Any:
        edit = _note(private=False, agent="b", value="Tabs")
        await asyncio.create_task(team.ok("bob", "memory.set", **edit))  # in a context of its own
        return await retire(note, held)

    await team.ok("bob", "memory.set", **_note(private=False, agent="b"))
    await team.note()
    monkeypatch.setattr(move_to_team, "_retire", changed_first)
    taken = await team.refused("ann", "memory.move_to_team", 409, "KEY_TAKEN", memory_key=KEY)
    assert taken["team"]["value"] == "Tabs"
    assert (await team.head(HOME)).tombstoned_at is None


async def test_the_same_text_under_another_key_stands_for_the_note_while_it_is_served(
    team: _Team,
) -> None:
    """The conflict check judges an ended memory too, which the team is not served."""
    theirs = _note(private=False, memory_key="style", agent="b", wait_for_verdict=True)
    await team.ok("bob", "memory.set", **theirs)
    await team.note()
    out = await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    assert (out["already_there"], out["memory_key"]) == (True, "style")
    await team.turn(TEAM, "style", valid_to=ENDED)
    await team.note(memory_key="again")
    out = await team.ok("ann", "memory.move_to_team", memory_key="again")
    assert (out["already_there"], out["memory_key"]) == (False, "again")
    row = await team.head(TEAM, "again")
    assert (row.status, row.duplicate_of, row.value) == ("active", "", TEXT)


async def test_a_row_the_team_is_not_served_stands_for_no_note(team: _Team) -> None:
    """The note's text in a superseded row beside another live text, in a proposal and in a
    memory that ended keep the note; a rejected row alone holds no key."""
    await team.note()
    await team.ok("bob", "memory.set", **_note(private=False, agent="b"))
    await team.turn(TEAM, KEY, status="superseded")
    await team.ok("bob", "memory.set", **_note(private=False, value="Tabs", agent="c"))
    taken = await team.refused("ann", "memory.move_to_team", 409, "KEY_TAKEN", memory_key=KEY)
    assert taken["team"]["value"] == "Tabs"
    waiting = {"memory_key": KEY, "new_key": "waiting"}
    await team.ok("bob", "memory.set", **_note(private=False, memory_key="waiting", agent="b"))
    await team.turn(TEAM, "waiting", status="proposed")
    await team.refused("ann", "memory.move_to_team", 409, "KEY_TAKEN", **waiting)
    ended = {"memory_key": KEY, "new_key": "ended"}
    await team.ok("bob", "memory.set", **_note(private=False, memory_key="ended", agent="b"))
    await team.turn(TEAM, "ended", valid_to=ENDED)
    await team.refused("ann", "memory.move_to_team", 409, "KEY_TAKEN", **ended)
    assert (await team.head(HOME)).tombstoned_at is None
    await team.turn(TEAM, "waiting", status="rejected")
    assert not (await team.ok("ann", "memory.move_to_team", **waiting))["already_there"]
    # Ended or superseded since, it is not what the note became.
    for since in ({"valid_to": ENDED}, {"valid_to": None, "status": "superseded"}):
        await team.turn(TEAM, "waiting", agent="helper", **since)
        await team.refused("ann", "memory.move_to_team", 404, "RESOURCE_NOT_FOUND", **waiting)


async def test_a_refused_move_changes_nothing(team: _Team) -> None:
    """A key the team holds with another text, and a pinned memory the note contradicts."""
    theirs = await team.ok("bob", "memory.set", **_note(private=False, value="Tabs", agent="b"))
    await team.ok("bob", "memory.pin", agent="b", memory_key="style", value=TEXT)
    await team.note(value=CLOSE)
    before = await team.held()
    taken = await team.refused("ann", "memory.move_to_team", 409, "KEY_TAKEN", memory_key=KEY)
    assert taken["private"] == {"key": KEY, "value": CLOSE}
    assert taken["team"] == {"key": KEY, "value": "Tabs", "memory_id": theirs["memory_id"]}
    await team.refused(
        "ann", "memory.move_to_team", 409, "PINNED_CONFLICT", memory_key=KEY, new_key="free"
    )
    await team.ok("bob", "blacklist.add", pattern="in every file", reason="no")
    await team.refused(
        "ann", "memory.move_to_team", 422, "BLACKLISTED", memory_key=KEY, new_key="free"
    )
    assert (await team.head(HOME)).tombstoned_at is None
    after = await team.held()
    # What the rule writes, and the write mark the server stores every few seconds.
    rules = ("blacklist", "audit_log", "agent_events", "governance_outbox", "namespace_write_marks")
    assert {t: n for t, n in after.items() if t not in rules} == {
        t: n for t, n in before.items() if t not in rules
    }
    named = await get_client().query_all(
        "SELECT count() AS n FROM loom.agent_events WHERE org = {org:String}"
        " AND namespace = {ns:String} AND operation = 'memory.move_to_team'",
        params={"org": team.org, "ns": TEAM},
    )
    assert named[0]["n"] == 0


@pytest.mark.parametrize("mode", ["read_only", "no_delete"])
async def test_a_lock_on_a_rejected_memory_refuses_the_move(team: _Team, mode: str) -> None:
    """The move would write over the memory and drop a lock that only an admin lifts."""
    at = {"agent": "helper", "memory_key": KEY}
    await team.ok("bob", "memory.set", **_note(private=False, value="Tabs"))
    await team.turn(TEAM, KEY, agent="helper", status="rejected")
    assert (await team.ok("bob", "memory.lock", **at, mode=mode, reason="settled"))["locked"]
    await team.note()
    await team.refused("ann", "memory.move_to_team", 423, "LOCKED", memory_key=KEY)
    assert (await team.head(TEAM)).lock_mode == mode
    assert (await team.head(HOME)).tombstoned_at is None


async def test_a_move_retires_the_older_rows_of_its_key_under_newest_wins(team: _Team) -> None:
    await team.newest_wins()
    theirs = _note(private=False, agent="b", value="Tabs", session_id="s1")
    await team.ok("bob", "memory.set", **theirs)
    await team.note()
    await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    row, older = await team.head(TEAM), await team.head(TEAM, agent="b", session="s1")
    assert (row.status, older.status) == ("active", "superseded")
    assert older.superseded_by == row.memory_id


async def test_a_note_no_search_returns_retires_no_row_of_its_key(team: _Team) -> None:
    """Behind a `high` note the team's search would lose the fact."""
    await team.newest_wins()
    theirs = _note(private=False, agent="b", value="Tabs", session_id="s1")
    await team.ok("bob", "memory.set", **theirs)
    await team.note(sensitivity="high")
    await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    row, older = await team.head(TEAM), await team.head(TEAM, agent="b", session="s1")
    assert (row.sensitivity, row.status, older.status) == ("high", "active", "active")


async def test_a_note_older_than_the_teams_fact_does_not_retire_it(team: _Team) -> None:
    """`newest_wins` orders two dated facts by their dates, not by when each arrived."""
    await team.newest_wins()
    later = _note(
        private=False,
        memory_key="deploys",
        agent="b",
        value="The payments team deploys on Tuesday",
        valid_at="2026-03-02T00:00:00Z",
        wait_for_verdict=True,  # the move's check reads its search document
    )
    await team.ok("bob", "memory.set", **later)
    await team.note(value="The payments team deploys on Monday", valid_at="2026-01-05T00:00:00Z")
    await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    row, theirs = await team.head(TEAM), await team.head(TEAM, "deploys", agent="b")
    assert (row.status, theirs.status) == ("conflicted", "conflicted")


async def test_a_move_marks_a_conflict(team: _Team) -> None:
    judged = _note(private=False, memory_key="style", agent="b", wait_for_verdict=True)
    theirs = await team.ok("bob", "memory.set", **judged)
    await team.note(value=CLOSE)
    await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    row, peer = await team.head(TEAM), await team.head(TEAM, "style", agent="b")
    assert (row.status, peer.status) == ("conflicted", "conflicted")
    assert (row.conflict_with, peer.conflict_with) == ([theirs["memory_id"]], [row.memory_id])
