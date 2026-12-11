"""The identity sentinel `Agent.call` stamps when a call names no run, user or
session ("-") reads as unset: memory.search with `run_id: "-"` reads every run's
rows, memory.update with `user_id` / `session_id` "-" (or `agent: "*"`) resolves
the key across the namespace, a startup context.pack reads every user's rows, and
run.begin mints an id of its own. An empty `user_id` or `session_id` on memory.set is
stored as "-". A named value still narrows, except a context.pack's
session: it names the session that reads, and narrows the pack's memories only under
`read_scope: own_session`."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("id-sentinel")


@pytest.mark.asyncio
async def test_search_with_the_run_sentinel_reads_rows_written_inside_a_run(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent

    ns = f"rs-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        run_id = (await a.run.begin(goal="Pick the deploy window"))["run_id"]
        await a.memory.set(
            "deploy:window",
            "Deploys go out on Tuesday mornings.",
            memory_type="semantic",
            run_id=run_id,
        )
        await a.memory.set(
            "deploy:freeze", "Deploys pause during the Tuesday freeze.", memory_type="semantic"
        )

    # Another agent reads every author's rows, so the writer's read-your-writes pass
    # cannot add the rows back.
    body = {"agent": "*", "query": "Tuesday deploys", "top_k": 10, "auto_touch": False}
    async with Agent(
        org=ORG, namespace=ns, agent="r", base_url=control_plane_url, api_key=tok
    ) as a:

        async def keys(want: set[str], **scope: str) -> set[str]:
            out = await a.call("memory.search", body, **scope)
            found = {h["memory_key"] for h in out["results"]}
            return found if found == want else set()

        # Embeddings land a moment after the write, so each read is polled.
        await eventually(
            lambda: keys({"deploy:window"}, run_id=run_id),
            description="a named run_id reads only that run's row",
        )
        await eventually(
            lambda: keys({"deploy:window", "deploy:freeze"}),
            description='the stamped run_id "-" reads every run\'s rows',
        )


@pytest.mark.asyncio
async def test_update_with_the_identity_sentinels_resolves_the_key_across_identities(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent

    ns = f"us-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(
            "deploy:day",
            "Deploys go out on Tuesday.",
            memory_type="semantic",
            user_id="u1",
            session_id="s1",
        )
        # The writer's own call stamps user_id and session_id "-".
        own = await a.call("memory.update", {"memory_key": "deploy:day", "value": "Wednesday."})

    async with Agent(
        org=ORG, namespace=ns, agent="r", base_url=control_plane_url, api_key=tok
    ) as a:
        other = await a.call(
            "memory.update", {"agent": "*", "memory_key": "deploy:day", "value": "Thursday."}
        )

    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        got = await a.memory.get("deploy:day", user_id="u1", session_id="s1")

    assert (own["updated"], own["reason"]) == (True, "")
    assert other["updated"] is True and other["new_version"] > own["new_version"]
    assert got is not None and got["value"] == "Thursday."
    # Both updates landed on the writer's row (read back under its own user and session)
    # and kept its author.
    assert own["memory_id"] == other["memory_id"] == got["memory_id"]
    assert got["agent"] == "w" and got["version"] == other["new_version"]


@pytest.mark.asyncio
async def test_a_set_with_an_empty_user_and_session_is_stored_and_read_under_the_default(
    control_plane_url: str, mint_test_token
) -> None:
    """A body's empty `user_id` and `session_id` are absent ones: the row is stored under
    "-" for both, and get, history, list and search that leave the fields out read it. It
    fails when the write keeps the empty strings: get, history and list then miss the row."""
    ns = f"eu-{uuid.uuid4().hex[:6]}"
    who = {"org": ORG, "namespace": ns, "agent": "w"}
    fact = "Deploys go out on Tuesday."
    headers = {"Authorization": f"Bearer {mint_test_token(org=ORG)}"}
    async with httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=30) as c:

        async def op(name: str, **body: Any) -> dict[str, Any]:
            r = await c.post(f"/v1/{name}", json={**who, **body})
            assert r.status_code == 200, r.text
            return r.json()

        wrote = await op(
            "memory.set",
            memory_key="deploy:day",
            value=fact,
            memory_type="semantic",
            user_id="",
            session_id="",
        )
        # Addressed by id, so the answer carries the tuple the row is stored under.
        stored = await op("memory.get_by_id", memory_id=wrote["memory_id"])
        got = await op("memory.get", memory_key="deploy:day")
        history = await op("memory.history", memory_key="deploy:day")
        listed = await op("memory.list")
        by_empty = await op("memory.get", memory_key="deploy:day", user_id="", session_id="")

        async def searched() -> bool:
            out = await op("memory.search", query="Tuesday deploys", top_k=5, auto_touch=False)
            return "deploy:day" in {h["memory_key"] for h in out["results"]}

        # Embeddings land a moment after the write, so the search is polled.
        await eventually(searched, description="a search that names no user finds the row")

    assert (stored["user_id"], stored["session_id"]) == ("-", "-")
    assert (got["found"], got["value"], got["memory_id"]) == (True, fact, wrote["memory_id"])
    assert (got["user_id"], got["session_id"]) == ("-", "-")
    assert [row["version"] for row in history["rows"]] == [wrote["version"]]
    assert [entry["memory_key"] for entry in listed["entries"]] == ["deploy:day"]
    # The empty strings read what leaving the fields out reads.
    assert by_empty["memory_id"] == wrote["memory_id"]


@pytest.mark.asyncio
async def test_startup_pack_with_the_identity_sentinels_reads_every_users_rows(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent

    ns = f"sp-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(
            "deploy:day",
            "Deploys go out on Tuesday.",
            memory_type="semantic",
            user_id="u1",
            session_id="s1",
        )

        # `Agent.call` stamps user_id and session_id "-".
        async def memories() -> str:
            pack = await a.call("context.pack", {"mode": "startup", "query": "", "top_k": 5})
            text = pack["sections"].get("memories", "")
            return text if "Deploys go out on Tuesday." in text else ""

        await eventually(memories, description="the startup pack recalls another user's row")


@pytest.mark.asyncio
@pytest.mark.parametrize("pack_session", ["s0", "-"])
async def test_startup_pack_skips_transcripts_before_its_limit(
    control_plane_url: str, mint_test_token, pack_session: str
) -> None:
    """A session's tool-call transcripts (and, across sessions, a reflection) are newer than
    its durable fact; the startup pack still serves the fact, whether it names the session
    or stamps "-" for every session."""
    from loom import Agent

    ns = f"sw-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(
            "deploy:day", "Deploys go out on Tuesday.", memory_type="semantic", session_id="s0"
        )
        for i in range(12):
            await a.call(
                "observe.record",
                {"tool_name": "Bash", "tool_input": {"command": f"ls {i}"}, "tool_output": "ok"},
                session_id="s0",
            )
        await a.memory.set(
            "reflection:r1", "Retries hid the drift.", memory_type="reflection", session_id="s1"
        )

        async def memories() -> str:
            pack = await a.call(
                "context.pack",
                {"mode": "startup", "query": "", "top_k": 3},
                session_id=pack_session,
            )
            text = pack["sections"].get("memories", "")
            return text if "Deploys go out on Tuesday." in text else ""

        text = await eventually(memories, description="the fact outlives newer transcripts")

    assert "ls " not in text and "Retries hid the drift." not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"query": "When do deploys go out?", "only_sections": ["memories", "decisions"]},
        {"mode": "startup", "query": ""},
    ],
    ids=["by query", "at startup"],
)
async def test_a_pack_naming_a_new_session_recalls_an_earlier_sessions_memory(
    control_plane_url: str, mint_test_token, body: dict[str, Any]
) -> None:
    """A pack's `session_id` names the session that reads (a coding plugin sends its own
    at every prompt): a fact an earlier session wrote comes back, and
    `read_scope: own_session` keeps the pack to the session it names."""
    from loom import Agent

    ns = f"ps-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    fact = "Deploys go out on Tuesday."
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(
            "deploy:day", fact, memory_type="semantic", user_id="u1", session_id="s-earlier"
        )

        async def memories(session_id: str, **fields: str) -> str:
            pack = await a.call(
                "context.pack",
                {**body, "top_k": 3, **fields},
                user_id="u1",
                session_id=session_id,
            )
            return pack["sections"].get("memories", "")

        async def recalled() -> bool:
            return fact in await memories("s-new")

        await eventually(recalled, description="a new session's pack recalls the fact")
        assert fact in await memories("s-earlier", read_scope="own_session")
        assert fact not in await memories("s-new", read_scope="own_session")
        # Another user's pack, bounded to that user, reads none of it from any session.
        other = await a.call("context.pack", {**body, "top_k": 3}, user_id="u2", session_id="s-new")
        assert fact not in other["sections"].get("memories", "")


@pytest.mark.asyncio
async def test_run_begin_with_the_run_sentinel_opens_a_run_of_its_own(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent

    ns = f"rb-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        # `Agent.call` stamps run_id "-": each begin gets a server-made id.
        first = await a.call("run.begin", {"goal": "Pick the deploy window"})
        second = await a.call("run.begin", {"goal": "Pick the deploy day"})
        got = await a.call("run.get", {"run_id": first["run_id"]})

    assert "-" not in (first["run_id"], second["run_id"])
    assert first["run_id"] != second["run_id"]
    assert got["run"]["goal"] == "Pick the deploy window"
