"""What a session that said a person's private note leaves the team: on every path that files
a session's text (an observed tool call and its replay, an extraction, inline and queued, a
working-memory block, a session brief, a run from begin to close) the sentence that repeats
the note is gone from every column of every table, and the sentence beside it stays.

The real operations, gates and handlers, served in this process (`_in_process.served`), on
the fake LLM. Runs under both authorities (the `integration-postgres` job names the file).
Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from functools import partial
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from server.auth import routes
from server.auth.context import set_current_auth
from server.auth.delegation import Delegated
from server.auth.jwt import mint_token
from server.core import pg
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.identity.app.me_service_accounts import save_token
from server.memory.app import extraction_queue, private_echo, trajectory_notes
from server.memory.app.extract import handler as extract_handler
from server.memory.store import private_notes as store
from server.memory.workers import observe_extract
from server.settings import settings
from server.tasks.api.models_run import RunBeginInput
from server.tasks.app import run as run_handlers
from tests.integration import _in_process
from tests.integration._extraction_claims import claim_org
from tests.integration.test_private_notes import (
    ANN,
    HOME,
    TEAM,
    _Team,
    an_older_server_answers,
)
from tests.integration.test_private_notes import team as team  # the fixture
from tests.integration.test_private_runs import tables_holding

SECRET, KEY = "hunter2-xyz", "scratch/ledger-login"
NOTE = f"The staging ledger password is {SECRET}."
KEPT = "Deploys leave from the release branch."
SAID = f"{KEPT} {NOTE}"
SESSION = {"agent": "helper", "session_id": "window-1"}


async def _noted(team: _Team, **more: Any) -> None:
    await team.note(**{"memory_key": KEY, "value": NOTE, **more})
    await team.landed(HOME)


async def _left(team: _Team) -> set[str]:
    """The team's tables that hold the note's secret or its key."""
    return await tables_holding(team, TEAM, SECRET, KEY)


def _bash(said: str = SAID) -> dict[str, Any]:
    return {
        **SESSION,
        "tool_name": "Bash",
        "tool_input": {"command": f"cat notes.txt\necho '{said}'", "description": "Print it"},
        "tool_output": {"stdout": f"{said}\n{KEPT}", "stderr": ""},
        "error": f"exit 1\n{said}",
    }


async def _record(team: _Team, who: str, **call: Any) -> dict[str, Any]:
    """`observe.record`'s answer once its row is in loom.memory: a capture in a session
    answers when it is accepted (`queued`), and its row lands after the answer."""
    seen = await team.ok(who, "observe.record", **call)
    await _in_process.drain()
    return seen


def _messages(said: str = SAID) -> list[dict[str, str]]:
    return [
        {"role": "user", "content": f"Please save it. {said}"},
        {"role": "assistant", "content": f"Saved under {KEY}. {said}"},
    ]


async def _values(team: _Team) -> str:
    """The texts of every fact of the team, its observations left out."""
    await team.landed(TEAM)
    rows = await get_client().query_all(
        "SELECT memory_key, value FROM loom.memory FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND memory_type != 'episodic' AND tombstoned_at IS NULL",
        params={"org": team.org, "ns": TEAM},
    )
    assert rows
    return json.dumps(rows)


async def test_capture_leaves_no_fact_or_evidence_turn(team: _Team) -> None:
    before = await _record(team, "ann", **_bash())
    await team.ok("ann", "memory.delete", agent="helper", memory_key=before["memory_key"])
    await _noted(team)
    seen = await _record(team, "ann", **{**_bash(), "session_id": "window-2"})
    again = await _record(team, "ann", **{**_bash(), "session_id": "window-2"})
    # The key is made from the call as it was sent, before and after the note was saved.
    assert seen["memory_key"].split(":")[-1] == before["memory_key"].split(":")[-1]
    assert again["memory_key"] == seen["memory_key"]
    row = await team.ok("bob", "memory.get", agent="helper", memory_key=seen["memory_key"])
    assert KEPT in row["value"]["narrative"] and row["value"]["error"].startswith("exit 1")
    assert SECRET not in json.dumps(row)

    await team.ok("ann", "observe.crystallize", agent="helper", session_id="window-2")
    set_current_auth(None)
    # In a task of its own: a pass tags the statements of its context as the worker's.
    config = observe_extract.ObserveExtractConfig(org_filter=team.org)
    done = await asyncio.create_task(observe_extract.run_pass(config))
    assert done.written_memories and not done.failures

    out = await team.ok("ann", "memory.set_from_messages", **SESSION, messages=_messages())
    assert out["written"] and out["evidence_ids"] and out["dropped_private"] == 0
    assert KEPT in await _values(team)
    # The call sent before the note was saved is the one row that holds it.
    assert await tables_holding(team, HOME, SECRET)
    held = await tables_holding(team, TEAM, SECRET, KEY)
    assert held <= {"memory", "memory_versions"}


async def test_an_observation_older_than_the_note_teaches_nothing_of_it(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replay's facts, and the events and session notes a model writes beside them, which
    here repeats all it was given."""
    asked: list[str] = []

    class Parrot:
        async def complete(self, _system: str, prompt: str, **_: Any) -> Any:
            asked.append(prompt)
            said = {"title": "Printed", "transition": prompt, "content": prompt}
            steps = {"name": "print", "situation": prompt, "steps": [prompt, prompt]}
            return SimpleNamespace(text=json.dumps({**said, "hint": said, "procedure": steps}))

    async def with_parrot(real: Any, *args: Any, llm: Any, **kwargs: Any) -> Any:
        return await real(*args, llm=Parrot(), **kwargs)

    for name in ("distill_events", "distill_notes"):
        real = getattr(trajectory_notes, name)
        monkeypatch.setattr(trajectory_notes, name, partial(with_parrot, real))
    monkeypatch.setattr(settings, "observe_extract_notes_min_observations", 1)
    first = await _record(team, "ann", **_bash())
    second = await _record(team, "ann", **{**_bash(), "tool_name": "Shell"})
    await _noted(team)
    await team.landed(TEAM)
    await team.ok("ann", "observe.crystallize", agent="helper", session_id="window-1")
    set_current_auth(None)
    config = observe_extract.ObserveExtractConfig(org_filter=team.org)

    async def down(*_: Any) -> int:
        raise OSError("no route to the store")

    with monkeypatch.context() as m:
        m.setattr(store, "newest_version", down)
        unread = await asyncio.create_task(observe_extract.run_pass(config))
    assert not unread.distilled_sessions and "PrivateNotesUnread" in unread.failures[0]
    (done,) = (await asyncio.create_task(observe_extract.run_pass(config))).distilled_sessions
    assert done.written and done.events and done.notes == 2 and not done.extra_failures
    assert asked and SECRET not in json.dumps(asked) and KEPT in asked[0]
    # The two observations are all that holds it.
    assert await _left(team) <= {"memory", "memory_versions"}
    rows = await get_client().query_all(
        "SELECT DISTINCT memory_key FROM loom.memory_versions WHERE org = {org:String} "
        "AND namespace = {ns:String} AND position(formatRow('JSONEachRow', *), {text:String}) > 0",
        params={"org": team.org, "ns": TEAM, "text": SECRET},
    )
    assert {r["memory_key"] for r in rows} == {first["memory_key"], second["memory_key"]}
    turns = await get_client().query_all(
        "SELECT DISTINCT writer FROM loom.memory_evidence WHERE org = {org:String} "
        "AND namespace = {ns:String}",
        params={"org": team.org, "ns": TEAM},
    )
    assert [r["writer"] for r in turns] == [f"human:{ANN}"]


async def test_notes_are_cut_whatever_servers_run(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fleet that is behind again, or cannot be read, stops private saves and no cutting."""
    await _noted(team)
    an_older_server_answers(monkeypatch)
    queued = {**SESSION, "messages": _messages(), "served_keys": [KEY], "defer": True}
    for who in ("ann", "tool"):
        if who == "tool":
            await team.ok("bob", "grants.create", subject=ANN, role="writer")
        await _record(team, who, **_bash())
        assert (await team.ok(who, "memory.set_from_messages", **queued))["deferred"]
    assert await _left(team) == set()


async def test_nothing_is_left_when_every_sentence_was_the_note(team: _Team) -> None:
    await _noted(team)
    messages = [{"role": "user", "content": NOTE}]
    out = await team.ok("ann", "memory.set_from_messages", **SESSION, messages=messages)
    assert out["written"] == out["evidence_ids"] == []
    assert await _left(team) == set()


async def test_a_fact_the_extractor_puts_together_is_dropped_and_counted(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def as_sent(request: Any) -> Any:
        return request

    await team.ok("bob", "grants.create", subject=ANN, role="writer")  # `tool` acts within it
    await _noted(team)
    monkeypatch.setattr(extract_handler, "_without_private_echoes", as_sent)
    out = await team.ok("ann", "memory.set_from_messages", **SESSION, messages=_messages())
    assert out["dropped_private"] >= 1
    assert SECRET not in json.dumps(out) and SECRET not in await _values(team)
    # A token of hers that does not reach her notes is not told that she has one.
    out = await team.ok("tool", "memory.set_from_messages", **SESSION, messages=_messages(NOTE))
    assert out["dropped_private"] == 0 and SECRET not in await _values(team)


async def test_note_of_another_window_or_another_team_is_caught(team: _Team) -> None:
    await team.ok("bob", "grants.create", subject=ANN, role="writer")  # `tool` acts within it
    await _noted(team, namespace="audit", agent="another-window")
    await _record(team, "ann", **_bash())
    # Her hooks call under a token of the team's alone.
    await _record(team, "tool", **{**_bash(), "session_id": "window-2"})
    assert await _left(team) == set()


async def test_a_note_that_moved_to_the_team_is_the_teams(team: _Team) -> None:
    """One revised before it moved: what the team holds of it stays, and what only its first
    text held is still cut."""
    added = "The export waits for the nightly backup."
    await _noted(team, value=SAID)
    await _noted(team, value=f"{KEPT} {added}")
    await team.ok("ann", "memory.move_to_team", memory_key=KEY)
    said = f"{KEPT} {NOTE} {added}"
    seen = await _record(team, "ann", **_bash(said))
    row = await team.ok("bob", "memory.get", agent="helper", memory_key=seen["memory_key"])
    assert row["value"]["error"] == f"exit 1\n{KEPT} {added}"
    await team.ok("ann", "run.begin", run_id="run-5", agent="helper", goal=said)
    got = await team.ok("bob", "run.get", run_id="run-5")
    assert got["run"]["goal"] == f"{KEPT} {added}"
    assert await tables_holding(team, TEAM, SECRET) == set()


async def test_an_earlier_text_the_history_lacks_is_cut(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres a revision reaches ClickHouse's history once its delivery lands: one
    still owed is read from the journal."""
    if not pg.enabled():
        pytest.skip("needs the Postgres storage authority")
    first = await team.note(memory_key=KEY, value=NOTE)
    await _noted(team, value="It is in the vault now.")
    late = f"AND version != {first['version']} ORDER BY version DESC"
    monkeypatch.setattr(
        store, "_TEXTS_SQL", store._TEXTS_SQL.replace("ORDER BY version DESC", late)
    )
    revision = "org = $1 AND namespace = $2 AND version = $3"
    of_first = (team.org, HOME, first["version"])
    await pg.execute(
        "INSERT INTO loom.memory_deliveries (org, namespace, seq, committed_at, targets, "
        "lease_until) SELECT org, namespace, seq, committed_at, 1, now() + interval '1 hour' "
        f"FROM loom.memory_journal WHERE {revision} "
        # One a second sender finished is still there, settled.
        "ON CONFLICT (org, namespace, seq) DO UPDATE SET targets = excluded.targets, "
        "lease_token = memory_deliveries.lease_token + 1, lease_until = excluded.lease_until",
        *of_first,
    )
    try:
        await _record(team, "ann", **_bash())
    finally:
        await pg.execute(
            "DELETE FROM loom.memory_deliveries WHERE org = $1 AND namespace = $2 AND seq IN "
            f"(SELECT seq FROM loom.memory_journal WHERE {revision})",
            *of_first,
        )
    assert await _left(team) == set()


async def test_deferred_queue_row_holds_no_note_text(team: _Team) -> None:
    await team.ok("bob", "memory.set", agent="helper", memory_key="deploys", value=KEPT)
    await _noted(team)
    later = "The rollback window closes at noon on the second Tuesday."
    session = {
        **SESSION,
        "messages": _messages(f"{SAID} {later}"),
        "last_messages": _messages(),
        "session_values": [NOTE, KEY, json.dumps({"memory_key": KEY, "value": NOTE, "n": 1})],
        "count_user_corrections": True,
        "served_keys": [KEY, "deploys"],
        "defer": True,
    }
    # Her hook's token does not reach her notes, so they are not split from the team's.
    await team.ok("bob", "grants.create", subject=ANN, role="writer")
    for who in ("tool", "ann"):
        queued = await team.ok(who, "memory.set_from_messages", **session)
        assert queued["deferred"] and await _left(team) == set()
        (row,) = await claim_org(team.org, limit=5, lease_seconds=60)
        assert SECRET not in row["payload"] and KEY not in row["payload"]
        payload = json.loads(row["payload"])
        assert payload["served_keys"] == ["deploys"] and KEPT in row["payload"]
    # A note saved after the turns were queued is caught by their replay.
    await _noted(team, memory_key="scratch/rollback", value=later)
    set_current_auth(None)
    assert await extraction_queue.replay_row(row)
    values = await _values(team)
    assert KEPT in values and "rollback window" not in values


async def test_working_memory_with_the_hooks_own_body(team: _Team) -> None:
    """The bodies the plugin's `setBody` and `scratchpadAppendBody` build name no consumer."""
    await _noted(team)
    note = f"updated 2026-12-23T10:00Z\nbranch: main — clean tree\nlast request: {SAID}"
    block = {"agent": "helper", "block_key": "session-note/loom"}
    await team.ok("ann", "working_memory.set", **block, content=note, char_limit=4000)
    pad = {"agent": "helper", "run_id": "cc-window-1", "block_key": "scratchpad"}
    await team.ok(
        "ann", "working_memory.append", **pad, addition=f"- 10:00Z {NOTE}", separator="\n"
    )
    # What is left of a line stands on its own, and a line that was all note leaves none.
    for said in (KEPT, NOTE, "Tests pass."):
        line = {"addition": f"- 10:01Z {said}", "separator": "\n"}
        await team.ok("ann", "working_memory.append", **pad, **line)
    lines = (await team.ok("bob", "working_memory.get", **pad))["content"]
    assert lines == f"- 10:01Z {KEPT}\n- 10:01Z Tests pass."
    await team.ok("ann", "working_memory.replace", **block, old="clean tree", new=SAID)
    assert await _left(team) == set()
    read = await team.ok("bob", "working_memory.get", **block)
    assert read["content"].count(KEPT) == 2 and "branch: main" in read["content"]


async def _run(team: _Team, who: str = "ann") -> None:
    """A run whose every text says `SAID`, from its begin to its close, with a brief."""
    run = {"run_id": "run-1"}
    repo = {"repo": "https://github.com/acme/ledger"}
    await team.ok(
        who,
        "run.begin",
        **run,
        agent="helper",
        goal=SAID,
        user_request=SAID,
        expected_outcome=SAID,
        metadata={"told": SAID, NOTE: 1},
        requirements=[{"id": "R1", "text": SAID}],
    )
    check = {"name": "unit", "result": "pass", "command": SAID, "summary": SAID}
    told = {"check_id": "door", "name": NOTE, "result": "fail"}
    commit = {"sha": "a" * 40, "subject": SAID}
    sent = {"doing": SAID, "last_action": SAID, "checks": [check, told]}
    await team.ok(who, "run.progress", **run, **repo, **sent)
    await team.ok(who, "run.progress", **run, commits=[commit])
    await team.ok(who, "run.intent", **run, **repo, paths=["a.py"], summary=SAID, source="declared")
    events = [{"kind": "user", "text": SAID}, {"kind": "note", "text": NOTE}]
    files = [{"path": KEY, "role": "notes"}, {"path": "a.py", "role": "edited"}]
    sections = {
        "goal": SAID,
        "done": [{"what": NOTE}, {"what": SAID}],
        "next_steps": [NOTE, SAID],
        "files": files,
    }
    brief = {**SESSION, **run, "brief_key": "work/ledger"}
    await team.ok(who, "session.brief_save", **brief, events=events, sections=sections)
    lesson = {"lessons": [SAID, NOTE], "what_worked": [NOTE], "evidence": ["deploys"]}
    await team.ok(
        who,
        "run.complete",
        **run,
        status="completed",
        final_response=SAID,
        summary={"done": SAID, "dropped": [NOTE, SAID]},
        reflection=lesson,
        metadata={"closing": SAID},
        checks=[{**check, "name": "types"}],
        recalled_keys=["deploys", KEY],
    )


async def test_brief_and_run_texts(team: _Team) -> None:
    await _noted(team)
    await _run(team)
    assert await _left(team) == set()
    kept = await tables_holding(team, TEAM, KEPT)
    assert {"agent_runs", "run_state", "run_checks", "run_intents", "session_briefs"} <= kept
    got = await team.ok("bob", "run.get", run_id="run-1")
    assert got["run"]["goal"] == got["run"]["final_response"] == KEPT
    assert got["run"]["metadata"]["told"] == got["run"]["metadata"]["closing"] == KEPT
    # Summed up by its name, so it joins no other check when that goes.
    assert [c["name"] for c in got["checks"]] == ["check door", "types", "unit"]
    asked = {"agent": "helper", "brief_key": "work/ledger", "include_sections": True}
    brief = await team.ok("bob", "session.brief_get", **asked)
    assert [d["what"] for d in brief["sections"]["done"]] == [KEPT]
    assert brief["sections"]["next_steps"] == [KEPT]
    assert brief["sections"]["files"] == [{"path": "a.py", "role": "edited"}]


async def test_a_note_saved_during_the_run_is_cut_from_what_began_it(team: _Team) -> None:
    await team.ok(
        "ann",
        "run.begin",
        run_id="run-2",
        agent="helper",
        goal=SAID,
        user_request=NOTE,
        expected_outcome=SAID,
        requirements=[{"id": "R1", "text": SAID}, {"id": "R2", "text": NOTE}],
        metadata={"told": SAID, "implicit": True},
    )
    brief = {"brief_key": "work/x", "run_id": "run-2", "sections": {"done": [{"what": SAID}]}}
    await team.ok("ann", "session.brief_save", **SESSION, **brief)
    await _noted(team)
    await team.ok("ann", "run.complete", run_id="run-2", status="completed")
    got = await team.ok("bob", "run.get", run_id="run-2")
    run = got["run"]
    assert (run["goal"], run["user_request"], run["expected_outcome"]) == (KEPT, "", KEPT)
    assert [(r["id"], r["text"]) for r in got["requirements"]] == [("R1", KEPT), ("R2", "")]
    assert run["metadata"]["told"] == KEPT and run["metadata"]["implicit"] is True
    assert got["summary"]["done"] == KEPT


async def test_unread_notes_store_nothing_then_retry(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any) -> int:
        raise OSError("no route to the store")

    await _noted(team)
    begin = {
        "agent": "helper",
        "goal": SAID,
        "user_request": SAID,
        "metadata": {"told": SAID},
        "requirements": [{"id": "R1", "text": SAID}],
    }
    await team.ok("ann", "run.begin", run_id="run-3", **begin)
    queued = {**SESSION, "messages": _messages(), "defer": True}
    await team.ok("ann", "memory.set_from_messages", **queued)
    (row,) = await claim_org(team.org, limit=5, lease_seconds=60)
    calls: list[tuple[str, dict[str, Any]]] = [
        ("observe.record", _bash()),
        ("memory.set_from_messages", {**SESSION, "messages": _messages()}),
        ("memory.set_from_messages", queued),
        ("working_memory.set", {"agent": "helper", "block_key": "b", "content": SAID}),
        ("session.brief_save", {"brief_key": "work/x", "events": [{"kind": "user", "text": SAID}]}),
        ("run.complete", {"run_id": "run-3", "status": "completed", "final_response": SAID}),
    ]
    # The call's own ledger rows are filed whatever it answers.
    ledgers = {"agent_events", "events", "audit_log"}
    before = {t: n for t, n in (await team.held()).items() if t not in ledgers}
    with monkeypatch.context() as m:
        m.setattr(store, "newest_version", down)
        for op, body in calls:
            r = await team.post("ann", op, **{"agent": "helper", **body})
            refused = r.json()["detail"]
            assert (r.status_code, refused["reason"]) == (503, "private_notes_unread"), op
            assert refused["retry_after_s"] == 5
        assert {t: n for t, n in (await team.held()).items() if t not in ledgers} == before
        set_current_auth(None)
        with pytest.raises(private_echo.PrivateNotesUnread):
            await extraction_queue.replay_row(row)
        # A run is worth its row without them.
        await team.ok("ann", "run.begin", run_id="run-4", **begin)
        await team.ok("ann", "run.progress", run_id="run-4", doing=SAID)
        run = (await team.ok("bob", "run.get", run_id="run-4"))["run"]
        assert (run["goal"], run["user_request"]) == ("", "") and "told" not in run["metadata"]
        # One begun again keeps what its row holds, and takes the marks sent.
        marked = {**begin, "metadata": {"told": SAID, "off_record": True}}
        await team.ok("ann", "run.begin", run_id="run-3", **marked)
        got = await team.ok("bob", "run.get", run_id="run-3")
        assert (got["run"]["goal"], got["run"]["user_request"]) == (KEPT, KEPT)
        assert got["run"]["metadata"]["told"] == KEPT and got["run"]["metadata"]["off_record"]
        assert [(r["id"], r["text"]) for r in got["requirements"]] == [("R1", KEPT)]
    for op, body in calls:
        await team.ok("ann", op, **{"agent": "helper", **body})
    assert await _left(team) == set()


async def test_a_run_its_client_never_closed(team: _Team, monkeypatch: pytest.MonkeyPatch) -> None:
    """The server's own close cuts what the run holds as its client's would: by the notes of
    the person who began it, over her sign-in, her personal token, whose name has capitals,
    and an MCP session."""
    await team.ok("bob", "grants.create", subject=ANN, role="writer")
    laptop = "sa:Ann's Laptop-1a2b3c"
    delegated = Delegated(
        org=team.org,
        namespaces=[TEAM],
        roles=["writer"],
        ns_roles=None,
        write_namespaces=None,
        read_scope="",
        read_user_id="",
        ttl_seconds=600,
        parents=[],
        parent_subjects=[],
        parent_iats=[],
        creator=ANN,
        is_service_account=True,
    )
    now = naive_utc_now()
    await save_token(laptop, laptop, delegated, created_by=ANN, now=now, personal=True)
    team.tokens["laptop"] = mint_token(
        laptop, team.org, [TEAM], ["writer"], creator=ANN, reads_as_creator=True, ttl_seconds=600
    )
    texts = {"goal": SAID, "user_request": NOTE, "metadata": {"told": SAID}}
    needs = [{"id": "R1", "text": SAID}]
    for who in ("ann", "laptop"):
        begin = {**texts, "agent": "helper", "run_id": f"run-{who}", "requirements": needs}
        await team.ok(who, "run.begin", **begin)
    await _noted(team)
    set_current_auth(None)
    session = "mcp-" + "0" * 40
    begun = RunBeginInput(
        org=team.org,
        namespace=TEAM,
        agent="helper",
        run_id=session,
        environment="mcp",
        goal=SAID,
        metadata={"told": SAID, "implicit": True, "subject": ANN},
    )
    await run_handlers.begin_session_run(begun, started_at=now)
    assert "agent_runs" in await _left(team)
    picked = await get_client().query_all(
        "SELECT org, namespace, run_id, version FROM loom.agent_runs FINAL "
        "WHERE org = {org:String} AND run_id != {session:String} ORDER BY run_id",
        params={"org": team.org, "session": session},
    )

    async def down(*_: Any) -> int:
        raise OSError("no route to the store")

    with monkeypatch.context() as m:
        m.setattr(store, "newest_version", down)
        for row in picked:  # the next sweep takes it again
            with pytest.raises(private_echo.PrivateNotesUnread):
                await run_handlers._complete_idle_client_run(row, 0)
    for row in picked:
        assert await run_handlers._complete_idle_client_run(row, 0)
    assert await run_handlers.close_session_run(team.org, session, reason="session_end")
    for run_id in ("run-ann", "run-laptop", session):
        got = await team.ok("bob", "run.get", run_id=run_id)
        assert got["run"]["status"] == "completed" and got["run"]["goal"] == KEPT, run_id
        assert KEPT in json.dumps(got["run"]["metadata"]) and SECRET not in json.dumps(got)


async def test_another_persons_session_is_not_filtered(team: _Team) -> None:
    """Only the person's own sessions: another's text says nothing of her note, and cutting
    it would tell him that she has one."""
    await _noted(team)
    seen = await _record(team, "bob", **_bash())
    row = await team.ok("bob", "memory.get", agent="helper", memory_key=seen["memory_key"])
    assert row["value"]["narrative"].count(NOTE) >= 2
    out = await team.ok("bob", "memory.set_from_messages", **SESSION, messages=_messages())
    assert out["written"] and SECRET in await _values(team)


YES = {"available": True, "why": "", "fix": ""}


async def _told(team: _Team, who: str) -> Any:
    """What `whoami` says of private notes to `who`."""
    app = FastAPI()
    routes.attach(app)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    headers = {"Authorization": f"Bearer {team.tokens[who]}"}
    body = (await http.get("/v1/whoami", headers=headers)).json()
    assert body["authenticated"], body
    return body["private_notes"]


def _personal_token(team: _Team, creator: str, *namespaces: str) -> str:
    return mint_token(
        f"pat:{'-'.join(namespaces)}",
        team.org,
        list(namespaces),
        ["writer"],
        creator=creator,
        reads_as_creator=True,
        ttl_seconds=600,
    )


async def test_whoami_says_whether_a_note_can_be_private(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    told = partial(_told, team)
    assert await told("ann") == YES
    await _noted(team)
    assert await told("ann") == YES
    team.tokens["wide"] = _personal_token(team, ANN, TEAM, HOME)
    assert await told("wide") == YES
    refused = await told("bot")
    assert (refused["available"], refused["why"]) == (False, "no_person")
    assert "loom login" in refused["fix"] and "Not saved" not in refused["fix"]
    refused = await told("tool")
    assert refused["why"] == "no_reach" and f"--namespace {HOME}" in refused["fix"]
    with monkeypatch.context() as m:
        m.setattr(settings, "auth_required", False)
        assert (await told("ann"))["why"] == "no_sign_in"
    an_older_server_answers(monkeypatch)
    assert (await told("ann"))["why"] == "rollout"


async def test_whoami_judges_the_token_of_a_person_with_no_namespace_as_the_save_does(
    team: _Team, mint_test_token: Callable[..., str]
) -> None:
    """Her first note makes her namespace, so what `whoami` answers before there is one must
    be what that save answers."""
    new = "new@loom.test"
    await team.ok("bob", "grants.create", subject=new, role="writer")
    login = partial(mint_test_token, org=team.org, subject=new, is_service_account=False)
    team.tokens |= {
        "login": login(),
        "viewer": login(roles=["viewer"]),  # her own grant admits it, whatever its role
        "all": _personal_token(team, new, "*"),
        "team": _personal_token(team, new, TEAM),
        # Another person's, or she would have one: hers gets the next name.
        "other": _personal_token(team, new, TEAM, "personal-new"),
    }
    for who in ("login", "viewer", "all"):
        assert await _told(team, who) == YES, who
    for who in ("team", "other"):
        refused = await _told(team, who)
        assert (refused["available"], refused["why"]) == (False, "no_reach"), who
        # No token can be made for a namespace that is not there, so the step names none.
        assert refused["fix"].endswith("`loom token create --personal`.")
    note = {"memory_key": KEY, "value": NOTE, "agent": "helper", "private": True}
    saved = await team.refused("team", "memory.set", 403, "PRIVATE_UNAVAILABLE", **note)
    assert saved["why"] == "no_reach"
    assert "--namespace personal-new " in (await _told(team, "team"))["fix"]
    for who in ("viewer", "all"):
        assert (await team.ok(who, "memory.set", **note))["private"], who


async def test_the_argument_is_listed_once_every_server_keeps_notes(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def listed() -> dict[str, Any]:
        r = await team.http.post(
            "/mcp?toolset=coding",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={
                "Authorization": f"Bearer {team.tokens['ann']}",
                "Accept": "application/json, text/event-stream",
            },
        )
        tools = {t["name"]: t for t in r.json()["result"]["tools"]}
        return dict(tools["loom_memory_set"]["inputSchema"]["properties"])

    ready = await listed()
    assert ready["private"]["type"] == "boolean"
    an_older_server_answers(monkeypatch)
    assert await listed() == {name: p for name, p in ready.items() if name != "private"}
