"""What automatic recall leaves out, end to end against the running control plane: a memory
nobody decided, and one tagged only with repositories the checkout does not answer to
(`X-Loom-Repo-Ids`; a file read names them in its `tags`). `context.pack`, its startup
listing, `memory.stack` and `memory.for_file` leave both out before their limits, so the
next row takes the place; `memory.search` and `memory.list` serve them, the undecided one
labelled."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity

AGENT = "claude-code"
HERE = "repo:0123abcdef"
UPSTREAM = "repo:1111111111"
ELSEWHERE = "repo:fedcba3210"
FILE = "src/billing/export.py"
QUERY = "release checklist of the billing service"


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "settled-recall")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


class _Space:
    """One namespace, and what each surface serves of it to a checkout that answers to
    `repos` (none = the request names no repository)."""

    def __init__(self, client: httpx.AsyncClient, me: dict[str, str]) -> None:
        self.client = client
        self.where = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}

    async def call(self, op: str, body: dict[str, Any], **headers: str) -> dict[str, Any]:
        r = await self.client.post(f"/v1/{op}", json={**self.where, **body}, headers=headers)
        assert r.status_code == 200, (op, r.text[:400])
        return dict(r.json())

    async def save(self, key: str, value: str, *tags: str, op: str = "memory.set") -> None:
        body = {"memory_key": key, "value": value, "tags": list(tags), "files": [FILE]}
        assert (await self.call(op, body))["memory_id"]

    async def packed(self, *repos: str, query: str = QUERY, top_k: int = 5, **body: Any) -> str:
        headers = {"X-Loom-Repo-Ids": ",".join(repos)} if repos else {}
        body = {"query": query, "top_k": top_k, "only_sections": ["memories", "decisions"], **body}
        return str((await self.call("context.pack", body, **headers))["rendered"])

    async def started(self, *repos: str, top_k: int = 5) -> str:
        return await self.packed(*repos, query="", top_k=top_k, mode="startup")

    async def stacked(self, *repos: str) -> set[str]:
        out = await self.call("memory.stack", {}, **{"X-Loom-Repo-Ids": ",".join(repos)})
        return {e["memory_key"] for e in out["entries"]}

    async def for_file(self, *repos: str) -> set[str]:
        """The rows a file read serves from a namespace it reads beside its own: the tag
        filter is for its own namespace alone."""
        body = {
            "namespace": f"{self.where['namespace']}-other",
            "extra_namespaces": [self.where["namespace"]],
            "path": FILE,
            "tags": list(repos),
        }
        return {h["memory_key"] for h in (await self.call("memory.for_file", body))["hits"]}

    async def searched(self, query: str = QUERY) -> dict[str, dict[str, Any]]:
        body = {"query": query, "top_k": 20, "include_tags": True}
        out = await self.call("memory.search", body, **{"X-Loom-Repo-Ids": HERE})
        return {h["memory_key"]: h for h in out["results"]}

    async def listed(self) -> set[str]:
        out = await self.call("memory.list", {"agent": "*"}, **{"X-Loom-Repo-Ids": HERE})
        return {e["memory_key"] for e in out["entries"]}


@pytest.fixture
def space(client: httpx.AsyncClient, me: dict[str, str]) -> _Space:
    return _Space(client, me)


# More rows than a pack asks its search for beyond one served row, so dropping them after
# the search would leave the pack empty.
STEPS = (
    "tag the build", "notify finance", "freeze the ledger", "rotate the signing key",
    "run the smoke suite", "drain the queue", "publish the changelog", "warm the cache",
    "check the dashboards", "close the milestone", "bump the version", "archive the logs",
)  # fmt: skip


async def test_rows_of_another_repository_take_no_place(space: _Space) -> None:
    """Fails when another repository's rows are dropped after a limit: they match the query
    best and are the newest, so they would fill every place and leave the pack empty."""
    ours = "Invoices of the billing service are exported as CSV"
    await space.save("ours", ours, HERE)
    theirs = [f"Release checklist of the billing service: {step}" for step in STEPS]
    for i, text in enumerate(theirs):
        await space.save(f"theirs_{i}", text, ELSEWHERE)

    for rendered in (await space.packed(HERE, top_k=1), await space.started(HERE, top_k=1)):
        assert ours in rendered
        assert not any(text in rendered for text in theirs)
    assert await space.for_file(HERE) == {"ours"}

    # The explicit reads serve what the pack left out.
    found = await space.searched()
    assert {f"theirs_{i}" for i in range(len(theirs))} <= found.keys()
    assert found["theirs_0"]["tags"] == [ELSEWHERE]
    assert await space.listed() == {"ours", *(f"theirs_{i}" for i in range(len(theirs)))}


async def test_a_fork_is_served_the_rows_of_both_its_repositories(space: _Space) -> None:
    texts = {
        "fork": "The fork builds the billing service with bazel",
        "upstream": "The upstream billing service pins its protobuf release",
        "untagged": "Release notes of the billing service go to finance",
        "other": "The release checklist of the mobile app needs a store review",
    }
    tags = {"fork": [HERE], "upstream": [UPSTREAM], "other": [ELSEWHERE]}
    for key, text in texts.items():
        await space.save(key, text, *tags.get(key, []))
    await space.save("pinned_other", "Pin the mobile toolchain", ELSEWHERE, op="memory.pin")

    def served(rendered: str) -> set[str]:
        return {key for key, text in texts.items() if text in rendered}

    both = {"fork", "upstream", "untagged"}
    assert served(await space.packed(HERE, UPSTREAM)) == both
    assert served(await space.packed(HERE)) == {"fork", "untagged"}
    assert served(await space.started(HERE, UPSTREAM)) == both
    assert "Pin the mobile toolchain" not in await space.started(HERE, UPSTREAM)
    assert await space.for_file(HERE, UPSTREAM) == both
    assert "pinned_other" not in await space.stacked(HERE, UPSTREAM)

    # `X-Loom-Repo` names the line of work alone: it leaves nothing out.
    line = {"X-Loom-Repo": HERE}
    packed = await space.call("context.pack", {"query": QUERY, "top_k": 5}, **line)
    assert served(str(packed["rendered"])) == texts.keys()
    stacked = await space.call("memory.stack", {}, **line)
    assert "pinned_other" in {e["memory_key"] for e in stacked["entries"]}


async def test_an_undecided_memory_is_served_only_when_asked_for(space: _Space) -> None:
    """A task pack, session start and a file read leave out an idea nobody decided; a pin
    decides it."""
    idea = "Move the billing release checklist to a wiki"
    pinned = "Keep the billing release checklist in the repository"
    decided = "The billing release checklist has two approvers"
    await space.save("idea", idea, "decision:proposed")
    await space.save("pinned_idea", pinned, "decision:proposed", op="memory.pin")
    await space.save("decided", decided)

    for rendered in (await space.packed(), await space.started()):
        assert idea not in rendered and "undecided" not in rendered
        assert pinned in rendered and decided in rendered
    assert await space.for_file() == {"pinned_idea", "decided"}

    found = await space.searched("billing release checklist wiki")
    assert found["idea"]["stage"] == "undecided"
    assert {"idea", "pinned_idea", "decided"} == await space.listed()
