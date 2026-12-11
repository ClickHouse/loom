"""The identity sentinel `Agent.call` stamps when a call names no run, user or
session ("-") reads as unset: memory.search with `run_id: "-"` reads every run's
rows, memory.update with `user_id` / `session_id` "-" (or `agent: "*"`) resolves
the key across the namespace, a startup context.pack reads every user's rows, and
run.begin mints an id of its own. A named value still narrows, except a context.pack's
session: it names the session that reads, and narrows the pack's memories only under
`read_scope: own_session`. An empty `user_id` addresses "-", not a row stored under
the empty string."""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.past_time_scenarios._harness import insert_version  # noqa: E402

ORG = unique_org("id-sentinel")
# What an operator runs to list the rows stored under an empty user or session, narrowed
# to one namespace.
_LIVE_UNDER_EMPTY = (
    "SELECT memory_key FROM loom.memory FINAL WHERE tombstoned_at IS NULL"
    " AND (user_id = '' OR session_id = '') AND org = {org:String}"
    " AND namespace = {ns:String} ORDER BY memory_key"
)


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
async def test_a_row_stored_under_an_empty_user_is_not_the_one_an_empty_user_addresses(
    control_plane_url: str, mint_test_token, ch_client: Any
) -> None:
    """No op stores an empty `user_id` or `session_id`, so the two rows are inserted
    straight into the store. A get, a list and a delete that send `user_id: ""` address
    "-": each answers as for a missing row and the row stays live, where the op
    addressed by id reads it. Under an empty session alone a get still reads the row:
    it looks the key up under any session of the same user."""
    ns = f"es-{uuid.uuid4().hex[:6]}"
    who = {"org": ORG, "namespace": ns, "agent": "w"}
    fact, hour = "Deploys go out on Tuesday.", "Deploys start at nine."
    row_id = str(uuid.uuid4())
    at = datetime.now(UTC) - timedelta(minutes=5)
    insert_version(ch_client, who, "deploy:day", fact, at, user_id="", memory_id=row_id)
    insert_version(ch_client, who, "deploy:hour", hour, at, session_id="")
    headers = {"Authorization": f"Bearer {mint_test_token(org=ORG)}"}
    async with httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=30) as c:

        async def op(name: str, **body: Any) -> dict[str, Any]:
            r = await c.post(f"/v1/{name}", json=body)
            assert r.status_code == 200, r.text
            return r.json()

        got = await op("memory.get", **who, memory_key="deploy:day", user_id="")
        listed = await op("memory.list", **who, user_id="")
        deleted = await op("memory.delete", **who, memory_key="deploy:day", user_id="")
        by_id = await op("memory.get_by_id", org=ORG, memory_id=row_id)
        by_session = await op("memory.get", **who, memory_key="deploy:hour", session_id="")

    assert got["found"] is False, got
    assert listed["entries"] == [], listed
    assert (deleted["tombstoned"], deleted["found"]) == (False, False), deleted
    live = ch_client.query(_LIVE_UNDER_EMPTY, parameters={"org": ORG, "ns": ns}).result_rows
    assert [key for (key,) in live] == ["deploy:day", "deploy:hour"]
    assert (by_id["found"], by_id["value"], by_id["user_id"]) == (True, fact, ""), by_id
    assert (by_session["found"], by_session["value"]) == (True, hour), by_session
    assert by_session["session_id"] == "", by_session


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
