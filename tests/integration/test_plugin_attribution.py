"""A coding plugin's hooks against this process's server over HTTP (`per_item_writes`),
through a loopback port that hands each request to it: its writes held while what labels
them cannot be read, and the run of a resumed session.

x read the copy `P`, whose list leaves out r, a reader of `eng`. While the item set of x's
write cannot be stored, the server answers the flusher's `memory.set` 503
`derivation_pending` and stores nothing: the flusher keeps the write whole in its durable
state. Once the set can be stored, the next flusher sends it again unchanged and it lands as
any write drawn from that read does: kept in x's own scope. A capture the server refuses
503 `derivation_pending` is kept by the capture hook with the headers of its hook call, and
the next flusher lands it unchanged under them.

A session whose earlier run, answered under another id than the session's own, read `P`
is resumed: the run hook's first `run.begin` names that run as `parent_run`, the server
links it, and x's write under the resumed run is kept in x's own scope, where a write under
a run that continues none is stored for every reader of `eng`. Where the earlier run is the
server's own id for the session's, the resumed begin is answered that run again: the link
is refused as the run itself, the begin goes again without it, and x's write under the run
is kept from its earlier reads.

A headless Codex session's run hook begins its `cx-` run, and x reads `P` in it. Over
Codex's MCP entry, x's `memory.set` is kept in x's own scope on the stateless revision,
whose declared `cx-` run holds the read, and in the session's connection and in another
one after a reconnect, where x's writer identity holds it; the `decision.record` beside
each is refused 422 `derived_from_mirror`: a decision is served to every reader of `eng`
and carries no item. Bot w's token names no person, so the
flusher's write under its run that read `P` is stored labelled with `P`, served to the
readers `P`'s list admits.

Runs against this process's ClickHouse (LOOM_CH_*), with node on PATH.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import socket
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from server.core.errors import DerivationPendingError
from server.memory.app import observe, run_reads
from server.memory.store import label_item_sets
from tests.integration._eventually import eventually
from tests.integration._mcp_revisions import in_session, opened, stateless
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SHADOW,
    Writes,
    X,
    kept_entries,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "integrations/claude-code-plugin/hooks"
CODEX_HOOKS = ROOT / "integrations/codex-plugin/hooks"
FLUSHER = HOOKS / "loom-flush.mjs"
TEXT = "The list price rises four percent next quarter."
# Codex's MCP entry: the toolset its URL names, and the name its MCP client gives.
CODING = "?toolset=coding"
CODEX_CLIENT = {"name": "codex-mcp-client", "version": "1.0.0"}
DECISION = {
    "category": "pricing",
    "scenario": "when the list price changes",
    "reasoning": "the list price rises next quarter",
    "outcome": "publish the new list with the export screen",
}
# The request headers the in-process client sets itself.
_OWN_HEADERS = {b"host", b"content-length", b"transfer-encoding"}


@contextlib.asynccontextmanager
async def _forwarding(
    http: httpx.AsyncClient, seen: list[dict[str, Any]] | None = None
) -> AsyncIterator[str]:
    """The base URL of a loopback port that hands each request to `http`, the in-process
    server's client, for a client that is another process; each request's path, body and
    answer go to `seen`."""

    async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        body, more = b"", True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        headers = [(k, v) for k, v in scope["headers"] if k.lower() not in _OWN_HEADERS]
        query = scope["query_string"].decode()
        url = scope["path"] + (f"?{query}" if query else "")
        r = await http.request(scope["method"], url, content=body, headers=headers)
        if seen is not None:
            seen.append({"path": scope["path"], "body": body, "answer": r.content})
        kind = r.headers.get("content-type", "application/json").encode()
        await send(
            {
                "type": "http.response.start",
                "status": r.status_code,
                "headers": [(b"content-type", kind)],
            }
        )
        await send({"type": "http.response.body", "body": r.content})

    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
    with socket.create_server(("127.0.0.1", 0)) as bound:
        serving = asyncio.create_task(server.serve(sockets=[bound]))
        try:
            async with asyncio.timeout(10):
                while not server.started:  # noqa: ASYNC110 — uvicorn sets a flag
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{bound.getsockname()[1]}"
        finally:
            server.should_exit = True
            await serving


def _private(path: Path, value: Any) -> None:
    """Write `value` as JSON to `path`, readable by its owner alone, as the plugin's state
    files are."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(value, f)


async def _node(home: Path, url: str, token: str, *args: str, stdin: bytes = b"") -> None:
    """One run of the hook script and arguments `args`, in `home`, against `url` with
    `token`, given `stdin`."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "TMPDIR": str(home),
        "LOOM_BASE_URL": url,
        "LOOM_API_KEY": token,
        "LOOM_MODE": "memory",
        "LOOM_NAMESPACE": ENG,
    }
    proc = await asyncio.create_subprocess_exec(
        "node", *args, env=env, cwd=home, stdin=asyncio.subprocess.PIPE
    )
    async with asyncio.timeout(60):
        await proc.communicate(stdin)


async def _flush(home: Path, url: str, token: str, job: dict[str, Any]) -> None:
    """One flusher run of `job`, in `home`, against `url` with `token`."""
    path = home / "loom-flush-1700000000000-1.json"
    _private(path, job)
    await _node(home, url, token, str(FLUSHER), str(path))


async def _hook(
    home: Path,
    url: str,
    token: str,
    script: str,
    payload: dict[str, Any],
    *,
    client: str = "claude-code",
) -> None:
    """One run of hook `script` for the event `payload` names, as `client` starts its
    plugin's copy."""
    event = str(payload["hook_event_name"])
    hook = str((CODEX_HOOKS if client == "codex" else HOOKS) / script)
    await _node(home, url, token, hook, event, client, stdin=json.dumps(payload).encode())


def _held(home: Path) -> list[Path]:
    return sorted((home / ".loom" / "state" / "held").glob("*.json"))


async def test_a_write_held_for_an_unreadable_record_is_sent_again_and_lands_kept(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    if not shutil.which("node"):
        pytest.skip("the flusher needs node on PATH")
    w = writes.w
    await writes.read(w.item_p)
    stored = label_item_sets.insert_set
    holding = True

    async def insert_set(*args: Any, **kwargs: Any) -> Any:
        if holding:
            raise RuntimeError("the item sets cannot be written")
        return await stored(*args, **kwargs)

    monkeypatch.setattr(label_item_sets, "insert_set", insert_set)
    body = {
        "org": w.org,
        "namespace": ENG,
        "agent": AGENT,
        "memory_key": "held-note",
        "value": TEXT,
    }
    token = w.tokens["xw"]

    async with _forwarding(w.http) as url:
        await _flush(tmp_path, url, token, {"posts": [{"op": "memory.set", "body": body}]})
        [held] = _held(tmp_path)
        entry = json.loads(held.read_text())
        assert (entry["op"], entry["attempts"]) == ("memory.set", 0), entry
        assert {k: entry["body"][k] for k in body} == body, entry
        assert token not in held.read_text(), "the token is kept as a fingerprint"
        assert await writes.heads("held-note") == []

        # The record reads again, and the write is due: the next flusher sends it unchanged.
        holding = False
        _private(held, {**entry, "next_ms": 0})
        await _flush(tmp_path, url, token, {"held": True})

    assert _held(tmp_path) == []
    (head,) = await writes.heads("held-note")
    assert (head["namespace"], head["user_id"], head["value"]) == (SHADOW, "x", TEXT), head
    assert kept_entries(head["entries"]) == ["user:x#kept"], head


def _requests(seen: list[dict[str, Any]], op: str) -> list[dict[str, Any]]:
    """The requests to `op` among `seen`, with their bodies and answers parsed."""
    return [
        {"body": json.loads(r["body"] or b"{}"), "answer": json.loads(r["answer"] or b"{}")}
        for r in seen
        if r["path"] == f"/v1/{op}"
    ]


async def test_a_capture_held_for_an_unreadable_record_lands_unchanged_under_its_hook_call(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The capture hook's `observe.record`, refused with the error a label read that fails
    raises, is kept with its hook call's headers; the next flusher sends it unchanged, and
    the observation is stored under the session that made it."""
    if not shutil.which("node"):
        pytest.skip("the hooks need node on PATH")
    w = writes.w
    store = observe._write_durably
    holding = True

    # The capture's one write, queued or stored before the answer.
    async def write(*args: Any, **kwargs: Any) -> Any:
        if holding:
            raise DerivationPendingError("the record of the session's reads cannot be read")
        return await store(*args, **kwargs)

    monkeypatch.setattr(observe, "_write_durably", write)
    session = f"s{uuid.uuid4().hex[:8]}"
    call = {
        "hook_event_name": "PostToolUse",
        "session_id": session,
        "tool_name": "Bash",
        "tool_input": {"command": "make test"},
        "tool_response": "ok",
        "cwd": str(tmp_path),
    }
    token = w.tokens["xw"]
    seen: list[dict[str, Any]] = []

    async with _forwarding(w.http, seen) as url:
        await _hook(tmp_path, url, token, "loom-capture.mjs", call)
        [held] = _held(tmp_path)
        entry = json.loads(held.read_text())
        [sent] = _requests(seen, "observe.record")
        assert (entry["op"], entry["session"], entry["body"]) == (
            "observe.record",
            session,
            {k: v for k, v in sent["body"].items() if k != "include_per_item"},
        ), entry
        assert entry["headers"]["x-loom-conversation-id"] == session, entry
        assert entry["headers"]["x-loom-hook-name"] == "loom-capture", entry

        holding = False
        _private(held, {**entry, "next_ms": 0})
        await _flush(tmp_path, url, token, {"held": True})

    assert _held(tmp_path) == []
    [_, again] = _requests(seen, "observe.record")
    assert again["body"] == sent["body"], again

    async def landed() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = await w.store.query_all(
            "SELECT session_id FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND startsWith(memory_key, {key:String}) AND tombstoned_at IS NULL"
            " SETTINGS select_sequential_consistency = 1",
            {"org": w.org, "ns": ENG, "key": f"obs:{session}:"},
        )
        return rows

    # A queued capture lands after its answer.
    rows = await eventually(landed, description="the capture's row")
    assert [r["session_id"] for r in rows] == [session], rows


async def test_a_resumed_sessions_run_continues_its_earlier_run_and_its_write_is_kept(
    writes: Writes,  # noqa: F811
    tmp_path: Path,
) -> None:
    if not shutil.which("node"):
        pytest.skip("the hooks need node on PATH")
    w = writes.w
    # The earlier run, which the server answered under another id than the session's own,
    # read `P`; SessionEnd left its id in the session's run state, no longer begun.
    earlier, session = f"r{uuid.uuid4().hex[:12]}", f"s{uuid.uuid4().hex[:8]}"
    await run_reads.begin(w.org, earlier, X)
    await writes.read(w.item_p, key=f"run:{earlier}")
    state = tmp_path / f"loom-run-{hashlib.sha1(session.encode()).hexdigest()[:12]}.json"
    _private(state, {"run_id": earlier})
    prompt = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session,
        "prompt": "go on with the price review",
        "cwd": str(tmp_path),
    }
    token = w.tokens["xw"]
    seen: list[dict[str, Any]] = []

    async with _forwarding(w.http, seen) as url:
        # A begin the hook's short bound cut is asked again by the next prompt.
        for _ in range(3):
            await _hook(tmp_path, url, token, "loom-run.mjs", prompt)
            if json.loads(state.read_text()).get("begun"):
                break
    begins = [r for r in _requests(seen, "run.begin") if r["answer"].get("run_id")]
    assert begins, seen
    begin = begins[-1]
    assert begin["body"]["parent_run"] == earlier, begin
    assert begin["answer"]["parent_run"] == earlier, begin
    resumed = str(begin["answer"]["run_id"])
    assert resumed != earlier, begin

    body = {"namespace": ENG, "agent": AGENT, "memory_key": "resumed-note", "value": TEXT}
    out = await w.ok("xw", "memory.set", body, **{"X-Loom-Run-Id": resumed})
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out
    # A run that continues none holds no read of `P`: its write is stored for every reader.
    fresh = await w.ok("xw", "run.begin", {"namespace": ENG, "agent": AGENT, "goal": "other"})
    other = {**body, "memory_key": "fresh-note"}
    out = await w.ok("xw", "memory.set", other, **{"X-Loom-Run-Id": str(fresh["run_id"])})
    assert not out.get("withheld"), out


async def test_a_resume_answered_the_servers_own_id_again_opens_the_earlier_run(
    writes: Writes,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Bot w holds the session's own run id in `eng`, so x's begin is answered the server's
    id for it, derived from the session; the resumed session's begin is answered that id
    again, so its link to it is refused `parent_is_self` and the begin goes again without
    it, and x's write under the run is kept from what the run read before."""
    if not shutil.which("node"):
        pytest.skip("the hooks need node on PATH")
    w = writes.w
    session = f"s{uuid.uuid4().hex[:8]}"
    asked = f"cc-{session}"
    begin = {"namespace": ENG, "agent": AGENT, "goal": "g", "run_id": asked, "session_id": session}
    assert (await w.ok("wr", "run.begin", begin))["run_id"] == asked
    state = tmp_path / f"loom-run-{hashlib.sha1(session.encode()).hexdigest()[:12]}.json"
    prompt = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session,
        "prompt": "go on with the price review",
        "cwd": str(tmp_path),
    }
    token = w.tokens["xw"]
    seen: list[dict[str, Any]] = []

    async with _forwarding(w.http, seen) as url:

        async def begun() -> str:
            # A begin the hook's short bound cut is asked again by the next prompt.
            for _ in range(3):
                await _hook(tmp_path, url, token, "loom-run.mjs", prompt)
                if (ran := json.loads(state.read_text())).get("begun"):
                    return str(ran["run_id"])
            raise AssertionError(seen)

        earlier = await begun()
        assert earlier != asked
        await writes.read(w.item_p, key=f"run:{earlier}")
        # SessionEnd leaves the run's id in the session's run state, no longer begun.
        _private(state, {"run_id": earlier})
        first = len(_requests(seen, "run.begin"))
        assert await begun() == earlier

    resumed = _requests(seen, "run.begin")[first:]
    linked = [r for r in resumed if "parent_run" in r["body"]]
    assert linked, resumed
    for r in linked:
        assert r["body"]["parent_run"] == earlier, r
        assert r["answer"]["detail"]["reason"] == "parent_is_self", r
    assert "parent_run" not in resumed[-1]["body"], resumed
    assert resumed[-1]["answer"]["run_id"] == earlier, resumed

    body = {"namespace": ENG, "agent": AGENT, "memory_key": "reopened-note", "value": TEXT}
    out = await w.ok("xw", "memory.set", body, **{"X-Loom-Run-Id": earlier})
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out


async def _codex_tool(
    http: httpx.AsyncClient,
    token: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    session: str = "",
    run: str = "",
) -> dict[str, Any]:
    """The result of one `tools/call` of `tool` on Codex's MCP entry: in the 2025-11-25
    session `session` when named, else stateless, declaring `run`."""
    params = {"name": tool, "arguments": arguments}
    if session:
        r = await in_session(http, token, session, "tools/call", params, query=CODING)
    else:
        r = await stateless(
            http, token, "tools/call", params, client=CODEX_CLIENT, run=run, query=CODING
        )
    assert r.status_code == 200 and "result" in r.json(), r.text[:400]
    return dict(r.json()["result"])


async def test_a_headless_codex_sessions_writes_naming_its_run_over_mcp_are_kept(
    writes: Writes,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Fails when the run hook does not begin the session's `cx-` run; when x's write over
    Codex's MCP entry is not kept in x's own scope on the stateless revision, where the
    `cx-` run it declares holds x's read of `P`, or in the session's connection and after a
    reconnect, where x's writer identity key holds it; or when the decision beside it is
    recorded."""
    if not shutil.which("node"):
        pytest.skip("the hooks need node on PATH")
    w = writes.w
    session = f"s{uuid.uuid4().hex[:8]}"
    state = tmp_path / f"loom-run-{hashlib.sha1(session.encode()).hexdigest()[:12]}.json"
    prompt = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": session,
        "prompt": "review the price list",
        "cwd": str(tmp_path),
    }
    token = w.tokens["xw"]

    async with _forwarding(w.http) as url:
        # A begin the hook's short bound cut is asked again by the next prompt.
        for _ in range(3):
            await _hook(tmp_path, url, token, "loom-run.mjs", prompt, client="codex")
            if (ran := json.loads(state.read_text())).get("begun"):
                break
    assert ran.get("begun"), ran
    run = str(ran["run_id"])
    assert run == f"cx-{session}", run
    decision = {"namespace": ENG, "agent": AGENT, "run_id": run, **DECISION}

    async def kept(key: str, **call: str) -> None:
        # A text of its own: one an earlier key holds is merged into it, and stores no row.
        note = {"namespace": ENG, "agent": AGENT, "memory_key": key, "value": f"{key}: {TEXT}"}
        wrote = await _codex_tool(w.http, token, "loom_memory_set", {**note, "run_id": run}, **call)
        assert wrote["isError"] is False, (key, wrote)
        (head,) = await writes.heads(key)
        assert (head["namespace"], head["user_id"]) == (SHADOW, "x"), (key, head)
        assert kept_entries(head["entries"]) == ["user:x#kept"], (key, head)
        refused = await _codex_tool(w.http, token, "loom_decision_record", decision, **call)
        assert refused["isError"] is True, (key, refused)
        assert "derived_from_mirror" in json.dumps(refused), (key, refused)

    # The stateless revision's request run is the one its `_meta` declares: x's read of
    # `P` under that run alone holds the write.
    await writes.read(w.item_p, key=f"run:{run}")
    await kept("codex-stateless", run=run)
    # A session connection's write is held by the MCP session's run and x's writer
    # identity key, under which a read over MCP records x's read of `P`.
    await writes.read(w.item_p)
    first = await opened(w.http, token, CODEX_CLIENT["name"], query=CODING)
    await kept("codex-session", session=first)
    reconnected = await opened(w.http, token, CODEX_CLIENT["name"], query=CODING)
    await kept("codex-reconnect", session=reconnected)


async def test_a_flushers_write_on_a_token_with_no_person_is_stored_labelled_with_its_items(
    writes: Writes,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Bot w's token names no person to keep a write for: the flusher's `memory.set` under
    w's run, which read `P`, is stored labelled with `P`, served to x and l, whom `P`'s list
    names, and to neither r nor bot b."""
    if not shutil.which("node"):
        pytest.skip("the flusher needs node on PATH")
    w = writes.w
    run = await writes.bot_run(f"cc-{uuid.uuid4().hex[:8]}", w.item_p)
    body = {
        "org": w.org,
        "namespace": ENG,
        "agent": AGENT,
        "memory_key": "bot-flushed",
        "value": TEXT,
    }
    seen: list[dict[str, Any]] = []

    async with _forwarding(w.http, seen) as url:
        job = {"posts": [{"op": "memory.set", "body": body, "headers": run}]}
        await _flush(tmp_path, url, w.tokens["wr"], job)

    assert _held(tmp_path) == []
    [sent] = _requests(seen, "memory.set")
    held = sent["answer"]["withheld"]
    assert (held["reason"], held["kept_in"]) == ("derived_from_mirror", None), sent
    (head,) = await writes.heads("bot-flushed")
    assert kept_entries(head["entries"]) == [], head
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p}
    for who in ("x", "l"):
        assert await writes.served(who, "bot-flushed"), who
    for who in ("r", "b"):
        assert not await writes.served(who, "bot-flushed"), who
