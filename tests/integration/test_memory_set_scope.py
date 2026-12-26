"""A direct save kept for one branch or session (`only_for`), or stored undecided
(`stage`), end to end against the running control plane: which later request the memory
reaches, how a search on another line labels it, and what a restatement does to its scope.

Under the Postgres authority a write answers before ClickHouse, which the startup pack and
the search read, holds it, so a read that a write must reach is polled.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from tests.integration._catalog import mcp
from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity

REPO = "repo:0123abcdef"
ON_X = {"X-Loom-Branch": "feat/x", "X-Loom-Repo": REPO}
ON_Y = {"X-Loom-Branch": "feat/y", "X-Loom-Repo": REPO}
KEY, VALUE = "test_broker", "Use the in-memory broker in the worker tests"


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "set-scope")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


def _body(me: dict[str, str], **fields: Any) -> dict[str, Any]:
    return {"org": me["org"], "namespace": me["namespace"], "agent": "claude-code", **fields}


async def _ok(
    client: httpx.AsyncClient, op: str, body: dict[str, Any], line: dict[str, str]
) -> dict[str, Any]:
    r = await client.post(f"/v1/{op}", json=body, headers=line)
    assert r.status_code == 200, (op, r.text[:400])
    return dict(r.json())


async def _set(
    client: httpx.AsyncClient, me: dict[str, str], line: dict[str, str], **fields: Any
) -> dict[str, Any]:
    body = _body(me, **{"memory_key": KEY, "value": VALUE, **fields})
    return await _ok(client, "memory.set", body, line)


async def _startup(client: httpx.AsyncClient, me: dict[str, str], line: dict[str, str]) -> str:
    packed = await _ok(client, "context.pack", _body(me, mode="startup", top_k=20), line)
    return str(packed["rendered"])


async def _recalled(
    client: httpx.AsyncClient,
    me: dict[str, str],
    line: dict[str, str],
    text: str = VALUE,
    *,
    wanted: bool = True,
) -> None:
    """Wait until the startup pack of a request on `line` holds `text`, or no longer does."""

    async def settled() -> bool:
        return (text in await _startup(client, me, line)) is wanted

    await eventually(settled, description=f"{text!r} recalled on {line}: {wanted}")


async def _hit(
    client: httpx.AsyncClient, me: dict[str, str], line: dict[str, str], **fields: str
) -> dict[str, Any]:
    """The search's hit of the memory, once it holds `fields`."""
    body = _body(me, query="in-memory broker worker tests", top_k=10)

    async def found() -> dict[str, Any] | None:
        results = (await _ok(client, "memory.search", body, line))["results"]
        hits = [h for h in results if h["memory_key"] == KEY]
        return next((h for h in hits if fields.items() <= h.items()), None)

    hit = await eventually(found, description=f"{KEY} found with {fields}")
    assert hit is not None
    return hit


async def test_a_branch_save_is_recalled_there_and_labelled_elsewhere(client, me) -> None:
    await _set(client, me, ON_X, only_for="branch")
    await _recalled(client, me, ON_X)
    for line in (ON_Y, {}):
        assert VALUE not in await _startup(client, me, line), line
    hit = await _hit(client, me, ON_Y)
    assert (hit["fact_scope"], hit["fact_branch"]) == ("branch", "feat/x")
    assert hit["fact_scope_label"] == "(branch feat/x only)"


async def test_a_save_that_tags_its_branch_and_repository_is_recalled_there(client, me) -> None:
    """An MCP client without a plugin sends neither header."""
    tags = ["branch:feat/x", REPO]
    note = _body(me, memory_key=KEY, value=VALUE, only_for="branch", tags=tags)
    await mcp(client, me["token"], "loom_memory_set", note, "?toolset=coding")
    await _recalled(client, me, ON_X)
    for line in (ON_Y, {**ON_X, "X-Loom-Repo": "repo:9999999999"}, {}):
        assert VALUE not in await _startup(client, me, line), line


async def test_a_session_save_follows_its_lineage(client, me) -> None:
    here, later = {"X-Loom-Lineage": "sess-a1"}, {"X-Loom-Lineage": "sess-b2"}
    await _set(client, me, here, only_for="session")
    await _recalled(client, me, here)
    assert VALUE not in await _startup(client, me, later)
    assert (await _hit(client, me, later))["fact_scope"] == "session"


async def test_a_plugins_agent_keeps_a_memory_for_its_session_or_branch(client, me) -> None:
    """The plugin's MCP connection names its conversation and repository, and never a
    lineage or a branch; its prompt recall names all of them."""
    plugin = {"X-Loom-Repo": REPO, "X-Loom-Client": "claude-code"}
    here, later = ({**plugin, "X-Loom-Lineage": s} for s in ("sess-a1", "sess-b2"))

    async def save(**fields: Any) -> dict[str, Any]:
        client.headers.update({**plugin, "X-Loom-Conversation-Id": "sess-a1"})
        try:
            query = "?toolset=coding&schema_profile=plugin"
            return await mcp(client, me["token"], "loom_memory_set", _body(me, **fields), query)
        finally:
            for name in (*plugin, "X-Loom-Conversation-Id"):
                del client.headers[name]

    async def recalls(text: str, line: dict[str, str]) -> bool:
        body = _body(me, mode="task", query=text, top_k=3, only_sections=["memories"])
        return text in (await _ok(client, "context.pack", body, line))["rendered"]

    await save(memory_key=KEY, value=VALUE, only_for="session")
    await eventually(lambda: recalls(VALUE, here), description="recalled in its session")
    assert not await recalls(VALUE, later)

    lint = "Skip the lint step until the config lands"
    tagged = {"memory_key": "lint", "value": lint, "tags": ["branch:feat/x"]}
    assert not (await save(**tagged, only_for="branch")).get("advisories")
    await eventually(lambda: recalls(lint, {**later, **ON_X}), description="recalled on its branch")
    assert not await recalls(lint, {**here, **ON_Y})

    slow = "Run the slow tests by hand"
    out = await save(memory_key="slow", value=slow, only_for="branch")
    assert [a.split(":")[0] for a in out["advisories"]] == ["branch_unknown"]
    await eventually(lambda: recalls(slow, here), description="kept for its session")
    assert not await recalls(slow, {**later, **ON_X})


async def test_a_restatement_narrows_a_rule_and_never_widens_it(client, me) -> None:
    await _set(client, me, ON_X)
    await _recalled(client, me, ON_Y)
    await _set(client, me, ON_X, only_for="branch")
    await _recalled(client, me, ON_Y, wanted=False)
    again = await _set(client, me, ON_Y)
    assert [a.split(":")[0] for a in again["advisories"]] == ["scope_kept"]
    got = await _ok(client, "memory.get", _body(me, memory_key=KEY), ON_Y)
    assert got["fact_scope"] == "branch"


async def test_a_bulk_restatement_narrows_a_rule_and_never_widens_it(client, me) -> None:
    lint = "Run lint before the tests"
    rules = [{"memory_key": KEY, "value": VALUE}, {"memory_key": "lint", "value": lint}]
    await _ok(client, "memory.bulk_set", _body(me, entries=rules), ON_X)
    await _recalled(client, me, ON_Y)
    await _recalled(client, me, ON_Y, lint)
    narrowed = [{**rules[0], "only_for": "branch"}, rules[1]]
    await _ok(client, "memory.bulk_set", _body(me, entries=narrowed), ON_X)
    await _recalled(client, me, ON_Y, wanted=False)
    assert lint in await _startup(client, me, ON_Y)
    await _ok(client, "memory.bulk_set", _body(me, entries=rules), ON_Y)
    got = await _ok(client, "memory.get", _body(me, memory_key=KEY), ON_Y)
    assert got["fact_scope"] == "branch"


async def test_a_batch_repeat_keeps_what_its_key_holds_by_then(client, me) -> None:
    rule = {"memory_key": KEY, "value": VALUE}
    batch = [{**rule, "only_for": "branch"}, {**rule, "sensitivity": "medium"}]
    await _ok(client, "memory.bulk_set", _body(me, entries=batch), ON_X)
    got = await _ok(client, "memory.get", _body(me, memory_key=KEY), {})
    assert (got["fact_scope"], got["sensitivity"]) == ("branch", "medium")
    # The scope went with the text the first entry replaced.
    batch = [{**rule, "value": "Use the real broker"}, rule]
    await _ok(client, "memory.bulk_set", _body(me, entries=batch), ON_X)
    got = await _ok(client, "memory.get", _body(me, memory_key=KEY), {})
    assert got["value"] == VALUE and "fact_scope" not in got


async def test_a_batch_repeat_of_a_merged_entry_meets_what_applies_everywhere(
    client, me, mint_test_token
) -> None:
    """The first entry merges into another agent's memory of the branch, so the second
    applies everywhere, where a pinned memory refuses it as it refuses the same memory.set."""
    # Fake-ngram embeddings put a near paraphrase under the default conflict threshold.
    ns = {"org": me["org"], "namespace": me["namespace"], "owner_email": "itest@loom"}
    admin = mint_test_token(org=me["org"], namespaces=["*"], roles=["admin"])
    await _ok(
        client,
        "namespace.register",
        {**ns, "conflict_threshold": 0.6},
        {"Authorization": f"Bearer {admin}"},
    )
    rule = "Always use 2-space indentation"
    close = f"{rule} throughout the project"
    await _ok(client, "memory.pin", _body(me, memory_key="indent", value=rule), {})
    await _recalled(client, me, {}, rule)
    theirs = {"agent": "codex", "memory_key": "indent_on_x", "value": close}
    await _set(client, me, ON_X, **theirs, only_for="branch", wait_for_verdict=True)
    await _recalled(client, me, ON_X, close)
    entry = {"memory_key": KEY, "value": close}
    batch = [{**entry, "only_for": "branch"}, {**entry, "sensitivity": "medium"}]
    out = await _ok(client, "memory.bulk_set", _body(me, entries=batch), ON_X)
    assert [r["conflict_verdict"] for r in out["written"]] == ["merge", "rejected"]
    assert (out["merged"], out["rejected_pinned"]) == ([KEY], [KEY])
    body = _body(me, **entry, wait_for_verdict=True)
    r = await client.post("/v1/memory.set", json=body, headers=ON_X)
    assert r.status_code == 409 and "PINNED_CONFLICT" in r.text, r.text[:400]
    assert (await _ok(client, "memory.get", _body(me, memory_key=KEY), {}))["found"] is False


async def test_a_pinned_memory_is_not_reopened(client, me) -> None:
    await _set(client, me, {}, pinned=True)
    entry = {"memory_key": KEY, "value": VALUE, "stage": "undecided"}
    r = await client.post("/v1/memory.set", json=_body(me, **entry))
    assert r.status_code == 422 and r.json()["detail"]["field"] == "stage", r.text
    out = await _ok(client, "memory.bulk_set", _body(me, entries=[entry]), {})
    assert out["skipped_pinned"] == [KEY]
    got = await _ok(client, "memory.get", _body(me, memory_key=KEY), {})
    assert got["pinned"] is True and got["tags"] == []


async def test_a_decided_save_merged_into_an_idea_says_how_to_decide_it(client, me) -> None:
    """The idea is another session's, so the same memory.set under its key would merge
    again; what the advisory names decides it, and says nothing of a person."""
    await _set(client, me, {}, stage="undecided", session_id="earlier", tags=["ci"])
    await _hit(client, me, {}, stage="undecided")
    out = await _set(
        client, me, {}, memory_key="broker_rule", stage="decided", wait_for_verdict=True
    )
    assert (out["conflict_verdict"], out["merged_into_key"]) == ("merge", KEY)
    assert [a.split(":")[0] for a in out["advisories"]] == ["still_undecided"]
    idea = _body(me, memory_key=KEY, session_id="earlier")
    got = await _ok(client, "memory.get", idea, {})
    assert got["stage"] == "undecided"
    tags = [t for t in got["tags"] if t != "decision:proposed"]
    await _ok(client, "memory.update", {**idea, "tags": tags}, {})
    got = await _ok(client, "memory.get", idea, {})
    assert (got["value"], got["tags"]) == (VALUE, ["ci"])
    assert (got.get("stage", ""), got.get("said_by", "")) == ("", "")


async def test_an_undecided_save_reads_undecided_until_it_is_decided(client, me) -> None:
    await _set(client, me, {}, stage="undecided")
    await _hit(client, me, {}, stage="undecided")
    await _set(client, me, {}, stage="decided")
    # A plain memory carries no stage: nothing marks it as an open idea.
    await _hit(client, me, {}, stage="")


async def test_a_save_that_names_no_line_is_refused(client, me) -> None:
    for only_for, line in (("branch", {}), ("branch", {"X-Loom-Repo": REPO}), ("session", {})):
        body = _body(me, memory_key=KEY, value=VALUE, only_for=only_for)
        r = await client.post("/v1/memory.set", json=body, headers=line)
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "SCOPE_UNKNOWN", r.text
    got = await _ok(client, "memory.get", _body(me, memory_key=KEY), {})
    assert got["found"] is False
