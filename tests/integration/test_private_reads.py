"""A person's private notes beside a team's own memories: `memory.search`, `memory.get`,
`memory.list`, `memory.for_file` and `loom_search` addressed to the team show the caller's
notes about it apart from its rows, and everybody else reads what they would without them,
the team's call ledger included.

The real operations, gates and handlers, served in this process (`_in_process.served`). Runs
under both authorities (the `integration-postgres` job names the file). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.jwt import mint_token
from server.core import instances, request_work
from server.core.ch import get_client
from server.memory.app import for_file, private_notes, read_batch
from server.memory.app.search import taken_up
from server.observability.events import get_emitter
from server.settings import settings
from server.transport.mcp_tools import PRIVATE_NOTES
from tests.integration import _in_process
from tests.integration.test_private_notes import ANN, HOME, TEAM, _Team
from tests.integration.test_private_notes import team as team  # the fixture

pytestmark = pytest.mark.usefixtures("unhurried")

FILE = "src/pay/retry.py"
RULE = "The payment retry limit is five attempts"
NOTE = "The payment retry limit is five attempts because my old service melted at six"
KEY = "note/retry-limit"
READ_OF_THE_KEY = 2  # the place of the get in READS
# The reads of a team, by name: the op and what it is asked.
READS: dict[str, tuple[str, dict[str, Any]]] = {
    "search": ("memory.search", {"query": RULE}),
    "loom_search": ("search.query", {"query": RULE, "namespace_scope": "this"}),
    "get": ("memory.get", {"agent": "helper", "memory_key": KEY}),
    "list": ("memory.list", {"agent": "*"}),
    "count": ("memory.list", {"agent": "*", "count_only": True}),
    "for_file": ("memory.for_file", {"path": FILE}),
}


@pytest.fixture
def unhurried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A busy machine holds a statement past the bound of a read beside an answer, which
    then says nothing of the notes. The cases here are about who is shown one; the cut has
    unit tests."""
    assert private_notes.beside.__kwdefaults__
    monkeypatch.setitem(private_notes.beside.__kwdefaults__, "seconds", 10.0)
    monkeypatch.setattr(taken_up, "BUDGET_S", 10.0)
    monkeypatch.setattr(for_file, "_TAKEN_UP_SECONDS", 10.0)
    monkeypatch.setattr(for_file, "_OWN_ROWS_SECONDS", 10.0)


async def _rule(team: _Team, **more: Any) -> None:
    await team.ok(
        "bob",
        "memory.set",
        agent="helper",
        memory_key="retry-limit",
        value=RULE,
        memory_type="semantic",
        files=[FILE],
        wait_for_verdict=True,
        **more,
    )
    await team.landed(TEAM)


async def _noted(team: _Team, **more: Any) -> dict[str, Any]:
    out = await team.note(**{"memory_key": KEY, "value": NOTE, "files": [FILE], **more})
    await team.landed(HOME)
    await _in_process.drain()
    return out


def _untimed(answer: Any) -> Any:
    """`answer` without its durations, which differ between any two calls."""
    if isinstance(answer, dict):
        return {k: _untimed(v) for k, v in answer.items() if k.split("_")[-1] != "ms"}
    return [_untimed(v) for v in answer] if isinstance(answer, list) else answer


def _with_the_note(coverage: dict[str, Any]) -> dict[str, Any]:
    """A list's `coverage` once the answer also holds one private note: its one leg counts one
    more hit."""
    (leg,) = coverage["legs"]
    return {**coverage, "legs": [{**leg, "hits": leg["hits"] + 1}]}


async def _reads(team: _Team, who: str) -> dict[str, str]:
    """The text of each read's answer."""
    return {
        name: json.dumps(_untimed(await team.ok(who, op, **asked)), indent=1)
        for name, (op, asked) in READS.items()
    }


async def _events(
    team: _Team, namespace: str, ops: Collection[str] = frozenset(op for op, _ in READS.values())
) -> tuple[list[dict[str, Any]], list[int]]:
    """What the call ledger holds of a namespace's reads, less what each cost: who asked
    what, what the answer held (`out_*`), its latency budget and how its reply was cut
    (`cut`); and the tokens of each answer."""
    await get_emitter().flush_now()
    await get_client().execute("SYSTEM FLUSH ASYNC INSERT QUEUE")
    rows = await get_client().query_all(
        "SELECT operation, memory_key, response_tokens, budget_ms, subject, success, args "
        "FROM loom.agent_events WHERE org = {org:String} AND namespace = {ns:String} "
        "AND operation IN {ops:Array(String)} ORDER BY ts, operation",
        params={"org": team.org, "ns": namespace, "ops": sorted(ops)},
    )
    for r in rows:
        cost = ("out_ch_", "out_pg_", "out_stage_", "out_loop_")
        r["args"] = {k: v for k, v in dict(r["args"]).items() if not k.startswith(cost)}
        if legs := r["args"].get("out_vector_legs"):
            # Parallel reads can finish in any order. Compare every leg, including repeats.
            r["args"]["out_vector_legs"] = sorted(json.loads(legs))
    sizes = [int(r.pop("response_tokens")) for r in rows]
    return [dict(r) for r in rows], sizes


async def _same_as_before(team: _Team, who: str) -> None:
    """Every read of `who` answers the same before and after Ann saves a note."""
    await _rule(team)
    before = await _reads(team, who)
    await _noted(team)
    shown = await _reads(team, "ann")
    assert all(HOME in shown[name] for name in ("search", "loom_search", "get", "list", "for_file"))
    after = await _reads(team, who)
    for name, answer in before.items():
        assert after[name] == answer, name


async def test_a_teammate_gets_the_same_bytes_as_without_notes(
    team: _Team, mint_test_token: Callable[..., str]
) -> None:
    team.tokens["cyd"] = mint_test_token(
        org=team.org, subject="cyd@loom.test", roles=["viewer"], is_service_account=False
    )
    await _same_as_before(team, "cyd")


async def test_a_namespace_admin_gets_nothing(team: _Team) -> None:
    await _same_as_before(team, "bob")


@pytest.mark.parametrize("token", ["her_bot", "tool"])
async def test_a_bot_reading_for_the_owner_gets_nothing(team: _Team, token: str) -> None:
    """The service account Ann created, and her token that does not reach her namespace."""
    await team.ok("bob", "grants.create", subject=ANN, role="writer")
    team.tokens["her_bot"] = mint_token(
        "svc:helper", team.org, ["*"], ["writer"], creator=ANN, ttl_seconds=600
    )
    await _same_as_before(team, token)


async def test_the_owner_gets_them_labelled(
    team: _Team, mint_test_token: Callable[..., str]
) -> None:
    await _rule(team)
    alone = {name: json.loads(answer) for name, answer in (await _reads(team, "ann")).items()}
    await _noted(team)
    seen = {name: json.loads(answer) for name, answer in (await _reads(team, "ann")).items()}
    labelled = {"memory_key": KEY, "private": True, "private_to": TEAM}

    memory = seen["loom_search"]["memory"]
    for notes in (seen["search"].pop("private_results"), memory.pop("private_results")):
        (note,) = notes
        assert labelled.items() <= note.items()
        assert (note["namespace"], note["fact_scope_label"]) == (HOME, "(private)")
        assert note["author"] == f"human:{ANN}"
    assert seen["search"] == alone["search"]
    assert seen["loom_search"] == alone["loom_search"]

    assert alone["get"]["found"] is False
    assert {"found": True, "namespace": HOME, "private": True, "private_to": TEAM}.items() <= (
        seen["get"].items()
    )

    (entry,) = seen["list"].pop("private_entries")
    assert labelled.items() <= entry.items()
    counted = {"private_total": 1}
    beside = {"private_namespace": HOME, "coverage": _with_the_note(alone["list"]["coverage"])}
    assert seen["list"] == alone["list"] | counted | beside
    assert seen["count"] == alone["count"] | counted

    *rules, note = seen["for_file"]["hits"]
    assert rules == alone["for_file"]["hits"]
    assert labelled.items() <= note.items() and note["namespace"] == HOME
    printed = seen["for_file"]["printed"][-1]
    assert (printed["memory_key"], printed["binding"]) == (KEY, False)
    assert printed["line"].startswith(f'- Your note (namespace "{HOME}", by ann')
    assert "(private)" in printed["line"] and printed["line"] in seen["for_file"]["rendered"]

    # The same label on a read of the home itself, and in the text an agent reads.
    at_home = await team.ok("ann", "memory.get", namespace=HOME, agent="helper", memory_key=KEY)
    assert (at_home["private"], at_home["private_to"]) == (True, TEAM)
    listed = await team.ok("ann", "memory.list", namespace=HOME, agent="*", private_to=TEAM)
    assert [e["memory_key"] for e in listed["entries"]] == [KEY]
    # Over MCP a token's first namespace is the one its search is addressed to.
    at_team = mint_test_token(
        org=team.org, subject=ANN, namespaces=[TEAM, HOME], is_service_account=False
    )
    r = await team.http.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_search", "arguments": READS["loom_search"][1]},
        },
        headers={
            "Authorization": f"Bearer {at_team}",
            "Accept": "application/json, text/event-stream",
        },
    )
    result = r.json()["result"]
    said = result["content"][0]["text"].split(PRIVATE_NOTES)[1]
    assert said.startswith(f"\n  - [{KEY}] (ns={HOME}) (private) ") and NOTE in said
    (note,) = result["structuredContent"]["memory"]["private_results"]
    assert labelled.items() <= note.items() and "similarity" not in note


async def test_another_teams_note_is_labelled_and_never_beside_this_team(team: _Team) -> None:
    await _rule(team)
    await _noted(team, namespace="payroll")
    assert not any('"private' in answer for answer in (await _reads(team, "ann")).values())
    wide = await team.ok("ann", "memory.search", query=RULE, namespace_scope="all_mine")
    note = next(h for h in wide["results"] if h["memory_key"] == KEY)
    assert (note["private"], note["private_to"]) == (True, "payroll")
    assert note["fact_scope_label"] == "(private)" and "private_results" not in wide


async def test_the_teams_paging_and_totals_do_not_move(team: _Team) -> None:
    for i in range(3):
        await team.ok(
            "bob",
            "memory.set",
            agent="helper",
            memory_key=f"rule/{i}",
            value=f"Rule number {i} of the payment service",
            memory_type="semantic",
            wait_for_verdict=True,
        )
    ask = {"agent": "*", "limit": 2}
    before = await team.ok("ann", "memory.list", **ask)
    await _noted(team)
    first = await team.ok("ann", "memory.list", **ask)
    notes = {k: first.pop(k) for k in ("private_entries", "private_total", "private_namespace")}
    assert first == before | {"coverage": _with_the_note(before["coverage"])}
    assert notes["private_total"] == 1
    # A later page and a read of another time have no word of them.
    later = await team.ok("ann", "memory.list", **ask, offset=2)
    assert len(later["entries"]) == 1 and "private" not in json.dumps(later)
    for op, asked in (
        ("memory.list", ask),
        ("memory.search", {"query": RULE}),
        ("memory.get", {"agent": "helper", "memory_key": KEY}),
    ):
        then = await team.ok("ann", op, **asked, known_as_of=datetime.now(UTC).isoformat())
        assert "private" not in json.dumps(then), op
    # A poll with the version read before the note was saved is unchanged and carries it.
    known = {"known_version": before["namespace_version"]}
    polled = await team.ok("ann", "memory.list", **ask, **known)
    assert polled["unchanged"] is True and {k: polled[k] for k in notes} == notes
    # A note the team was given is no deleted note.
    await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    await _in_process.drain()
    gone = await team.ok("ann", "memory.list", agent="*", include_tombstoned=True)
    assert KEY in [e["memory_key"] for e in gone["entries"]] and "private_total" not in gone


async def test_receipts_are_filed_in_the_home(team: _Team, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _migration: True)
    await _rule(team)
    await _noted(team)
    await _reads(team, "ann")
    await _in_process.drain()
    # In a task of its own: it tags the statements of its context as the server's.
    await asyncio.create_task(read_batch._send_queued())
    rows = await get_client().query_all(
        "SELECT operation, groupUniqArray(namespace) AS filed FROM loom.read_receipts "
        "WHERE org = {org:String} AND item_key = {key:String} GROUP BY operation",
        params={"org": team.org, "key": KEY},
    )
    assert {r["operation"]: r["filed"] for r in rows} == {op: [HOME] for op, _ in READS.values()}


def _served(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """The namespaces each reply from here on serves from, a set for each call: what the
    run's record of its reads takes (`run_reads.record_reply`)."""
    collect, served = request_work.collect_served, list[set[str]]()

    @contextmanager
    def collected() -> Iterator[request_work.Served]:
        with collect() as noted:
            yield noted
        served.append(noted.namespaces)

    monkeypatch.setattr(request_work, "collect_served", collected)
    return served


async def test_a_reply_that_serves_a_note_served_from_the_home(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the run writes next is labelled from it."""
    await _rule(team)
    await _noted(team)
    served = _served(monkeypatch)
    await _reads(team, "ann")
    by_read = dict(zip(READS, served, strict=True))
    assert HOME not in by_read.pop("count")  # it serves no entry
    assert all(HOME in namespaces for namespaces in by_read.values()), by_read
    served.clear()
    await _reads(team, "bob")
    assert not any(HOME in namespaces for namespaces in served)


async def test_the_teams_ledger_shows_no_difference(team: _Team) -> None:
    await _rule(team)
    await _reads(team, "ann")
    await _noted(team)
    before, sizes = await _events(team, TEAM)
    await _reads(team, "ann")
    after, sizes_after = await _events(team, TEAM)
    # The note that answered a get is a read of the home.
    assert after[len(before) :] == [r for r in before if r["operation"] != "memory.get"]
    at_home, _ = await _events(team, HOME)
    assert [r["operation"] for r in at_home] == ["memory.get"]
    # A search's answer holds its durations, a few tokens more or less.
    del sizes[READ_OF_THE_KEY]
    assert sizes_after[len(before) :] == pytest.approx(sizes, abs=20)


@pytest.mark.parametrize("name", ["search", "loom_search", "list"])
async def test_the_teams_ledger_shows_no_difference_of_a_cut_reply(team: _Team, name: str) -> None:
    """Nor does the reply: it holds the rows of the team it would hold with no note."""
    op, asked = READS[name]
    for job in ("refund", "payout", "invoice", "ledger", "export", "report"):
        rule = {"memory_key": f"rule/{job}", "value": f"{RULE} in the {job} job"}
        rule["wait_for_verdict"] = True
        await team.ok("bob", "memory.set", agent="helper", memory_type="semantic", **rule)
    whole = len(json.dumps(await team.ok("bob", op, **asked), separators=(",", ":")))
    asked = {**asked, "reply_chars": whole - 1_000}
    alone = await team.ok("ann", op, **asked)
    assert alone["cut"]["dropped"] and '"private' not in json.dumps(alone)
    await _noted(team)
    before, _ = await _events(team, TEAM)
    seen = await team.ok("ann", op, **asked)

    def rows(out: dict[str, Any]) -> list[str]:
        found = out.get("entries") or out.get("results") or out["memory"]["results"]
        return [r["memory_key"] for r in found]

    assert rows(seen) == rows(alone) and seen["cut"]["dropped"] == alone["cut"]["dropped"]
    (*_, last), _ = await _events(team, TEAM)
    for row in (before[-1], last):  # the advice for a namespace whose rules look alike
        row["args"].pop("out_hint_code", None)
    assert "cut" in last["args"] and last == before[-1]


@pytest.mark.parametrize("name", ["search", "loom_search"])
async def test_a_note_ranked_among_the_teams_rows_is_in_no_record_of_the_team(
    team: _Team, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """An `all_mine` search finds the caller's note as a row of their own namespace."""
    monkeypatch.setattr(settings, "search_trace_log_enabled", True)
    op, asked = READS[name]
    asked = {**asked, "namespace_scope": "all_mine"}
    await _rule(team)
    await team.ok("ann", op, **asked)
    # Its own fact: a restatement of the rule would be dropped from the ranking.
    await _noted(team, value="The payment retry limit is six attempts here")
    before, sizes = await _events(team, TEAM)
    seen = await team.ok("ann", op, **asked)
    ranked = seen["results"] if name == "search" else seen["memory"]["results"]
    assert [h["memory_key"] for h in ranked if h.get("private")] == [KEY]
    after, sizes_after = await _events(team, TEAM)
    # What a verdict says of the whole ranking may move with the note; no count of rows does.
    counts = ("out_served_n", "out_section_hits", "out_candidates_total")
    first, second = ({k: r["args"].get(k) for k in counts} for r in after)
    assert first == second and first["out_served_n"] == "1" and before == after[:1]
    assert sizes_after[1:] == pytest.approx(sizes, abs=20)

    await _in_process.drain()
    await get_client().execute("SYSTEM FLUSH ASYNC INSERT QUEUE")
    for table in ("memory_exposures", "search_trace_log"):
        rows = await get_client().query_all(
            f"SELECT returned_keys FROM loom.{table} "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            params={"org": team.org, "ns": TEAM},
        )
        assert rows and {k for r in rows for k in r["returned_keys"]} == {"retry-limit"}, table


async def test_a_note_past_the_page_is_in_no_count_of_the_team(team: _Team) -> None:
    """An `all_mine` search of one row ranks the rule first and the caller's note second, on
    the page its handle reads."""
    asked: dict[str, Any] = {"query": RULE, "namespace_scope": "all_mine", "top_k": 1}
    await _rule(team)
    await team.ok("ann", "memory.search", **asked, paging=True)
    await _noted(team, value="The payment retry limit is six attempts here")
    first = await team.ok("ann", "memory.search", **asked, paging=True)
    assert [h["memory_key"] for h in first["results"]] == ["retry-limit"]
    # The page is stored by an insert the search does not wait for.
    await get_client().execute("SYSTEM FLUSH ASYNC INSERT QUEUE")
    page = await team.ok("ann", "memory.search", **asked, page=first["next_page"])
    assert [h["memory_key"] for h in page["results"]] == [KEY], page["abstain_code"]
    assert (first["candidates_total"], page["candidates_total"]) == (2, 2)
    rows, _ = await _events(team, TEAM)
    counted = [(r["args"]["out_candidates_total"], r["args"]["out_served_n"]) for r in rows]
    assert counted == [("1", "1"), ("1", "1"), ("1", "0")]


@pytest.mark.parametrize("wider", ["all_mine", "extra_namespaces"])
async def test_a_file_read_of_the_callers_other_namespaces_keeps_the_teams_record(
    team: _Team, monkeypatch: pytest.MonkeyPatch, wider: str
) -> None:
    """The read that adds what the caller wrote elsewhere for the file: by the deployment's
    default scope no private note is one of those rows, and one that names the caller's own
    namespace lists every note of it. The team's ledger counts none in either."""
    tags = ["repo:acme/payments"]
    asked: dict[str, Any] = {"path": FILE, "tags": tags}
    if wider == "all_mine":
        monkeypatch.setattr(settings, "memory_search_default_namespace_scope", "all_mine")
    else:
        asked["extra_namespaces"] = [HOME]
    await _rule(team, tags=tags)
    mine = {"memory_key": "plain/retry", "value": "My own service retries twice"}
    in_home = {"namespace": HOME, "agent": "helper", "memory_type": "semantic", "tags": tags}
    await team.ok("ann", "memory.set", **in_home, **mine, files=[FILE])
    await _in_process.drain()
    alone = await team.ok("ann", "memory.for_file", **asked)
    assert {h["memory_key"] for h in alone["hits"]} == {"retry-limit", "plain/retry"}
    await _noted(team, tags=tags)
    await _noted(team, namespace="payroll", memory_key="note/payroll", tags=tags)

    seen = await team.ok("ann", "memory.for_file", **asked)
    notes = {h["memory_key"]: h["private_to"] for h in seen["hits"] if h.get("private")}
    assert [h for h in seen["hits"] if not h.get("private")] == alone["hits"]
    if wider == "all_mine":
        assert notes == {KEY: TEAM} and seen["hits"][-1]["memory_key"] == KEY
    else:
        assert notes == {KEY: TEAM, "note/payroll": "payroll"}
    lines = {p["memory_key"]: p["line"] for p in seen["printed"]}
    assert all("(private)" in lines[key] for key in notes)
    (before, after), (size, size_after) = await _events(team, TEAM)
    assert (after, size_after) == (before, size)


async def test_a_colleague_who_took_the_home_up_reads_no_note_of_it(
    team: _Team, mint_test_token: Callable[..., str]
) -> None:
    """Dan reads Ann's own namespace and took it up: the reads beside his team's answer him
    what she keeps there for everyone, and none of her private notes."""
    dan = "dan@loom.test"
    await _rule(team)
    await _noted(team)
    plain = {"memory_key": "plain/retry", "value": f"{RULE} in my own service", "files": [FILE]}
    asked = {"namespace": HOME, "agent": "helper", "memory_type": "semantic", **plain}
    await team.ok("ann", "memory.set", **asked)
    await team.ok("ann", "grants.create", namespace=HOME, subject=dan, role="viewer")
    await _in_process.drain()
    team.tokens["dan"] = mint_test_token(
        org=team.org, subject=dan, namespaces=[TEAM], roles=["writer"], is_service_account=False
    )
    await team.ok("dan", "namespace.mark_seen", namespace=HOME)
    for op, more in (
        ("memory.search", {"query": RULE, "namespace_scope": "taken_up"}),
        ("memory.for_file", {"path": FILE, "include_taken_up": True}),
        ("context.pack", {"query": RULE, "agent": "helper", "namespace_scope": "taken_up"}),
    ):
        seen = json.dumps(await team.ok("dan", op, **more))
        assert "plain/retry" in seen, op
        assert KEY not in seen and NOTE not in seen, op
