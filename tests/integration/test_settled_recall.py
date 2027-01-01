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

from tests.integration._eventually import eventually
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

    async def save(
        self, key: str, value: str, *tags: str, op: str = "memory.set", **more: Any
    ) -> None:
        body = {"memory_key": key, "value": value, "tags": list(tags), "files": [FILE], **more}
        body["wait_for_verdict"] = True  # the packs that follow read it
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


async def test_an_idea_takes_no_decided_memory_with_it(space: _Space) -> None:
    """Fails when a decided memory leaves the pack's search as the repeat of a better match,
    an idea the pack then drops: the pack prints neither."""
    longer, same = "Cache CI in Redis with a one-day TTL", "Deploy the docs from a tag"
    await space.save("cache", "Cache CI in Redis", "decision:proposed")
    await space.save("cache_ttl", longer)
    # The idea is the closer match, though a search ranks it below the decided memory.
    found = await space.searched("Cache CI in Redis")
    assert found["cache"]["similarity"] > found["cache_ttl"]["similarity"]
    rendered = await space.packed(query="Cache CI in Redis")
    assert longer in rendered and "/cache " not in rendered

    # Another writer decided the same words under the same key.
    await space.save("docs", same, "decision:proposed")
    await space.save("docs", same, agent="codex")
    assert (await space.searched(same))["docs"]["stage"] == "undecided"
    assert same in await space.packed(query=same)


async def test_a_promoted_idea_is_no_decision(
    space: _Space, me: dict[str, str], mint_test_token: Any
) -> None:
    """Fails when promoting a proposal, whose copy holds no tags, brings it into a pack as a
    decision. A pin decides it."""
    idea = "Back up the ledger to cold storage"
    for i, step in enumerate(STEPS):  # a copy is found by its key's words when these are rare
        await space.save(f"step_{i}", step)
    row = {"memory_type": "decision"}
    await space.save("invoice_backup_target", idea, "decision:proposed", **row)
    admin = mint_test_token(org=me["org"], namespaces=["*"], roles=["admin"])
    promoted = {"memory_key": "invoice_backup_target", "target_key": "invoice_backup_plan"}
    await space.call("memory.promote", promoted, Authorization=f"Bearer {admin}")

    question = {"query": "invoice backup plan", "top_k": 20}
    assert idea not in await space.packed(**question)
    await space.save("invoice_backup_target", idea, "decision:proposed", op="memory.pin", **row)
    assert idea in await space.packed(**question)


@pytest.mark.parametrize("tag", ["decision:proposed", ELSEWHERE])
async def test_a_pack_states_no_current_value_from_a_memory_it_leaves_out(
    space: _Space, tag: str
) -> None:
    """Fails when the current-state line of a "how many" question is read from an idea or
    from another repository's memory: that read sees no tags."""
    value = "The billing service runs 12 Kafka brokers"
    await space.save("brokers", value, tag, entities=["kafka"], valid_at="2026-03-05T00:00:00Z")
    question = "How many Kafka brokers do we have?"
    rendered = await space.packed(HERE, query=question)
    assert "brokers" not in rendered and "12" not in rendered
    assert "brokers" in await space.searched(question)


async def test_a_packs_count_and_sum_rest_on_the_memories_it_serves(space: _Space) -> None:
    """Fails when a pack counts what another repository, another session or an undecided
    memory holds, and lists it by name."""

    def spent(key: str, amount: int, what: str, *tags: str) -> dict[str, Any]:
        operand = {"predicate": "spent", "object": what, "category": "gear"}
        return {
            "memory_key": key,
            "value": f"We spent {amount} on a {what}",
            "tags": list(tags),
            "derived": [{**operand, "numeric_value": amount}],
        }

    entries = [
        spent("ours", 40, "helmet", HERE),
        spent("theirs", 700, "crane", ELSEWHERE),
        spent("idea", 9000, "satellite", "decision:proposed"),
        spent("elsewhen", 80000, "submarine", "scope:session"),
    ]
    await space.call("memory.bulk_set", {"entries": entries})
    question = {"query": "How many gear did we spend on?", "top_k": 5}

    async def all_counted() -> bool:
        found = (await space.call("memory.search", question)).get("derived_aggregate")
        return bool(found) and found["count"] == len(entries)

    await eventually(all_counted, description="every operand counted by memory.search")
    rendered = await space.packed(HERE, query=question["query"])
    assert "helmet" in rendered and "count = 1" in rendered
    assert not any(what in rendered for what in ("crane", "satellite", "submarine"))


async def test_a_pack_computes_no_time_between_two_memories(space: _Space) -> None:
    """Fails when a pack prints a time computed from two memories, whose row names neither."""
    space.where["agent"] = "*"  # the date read matches the request's agent alone
    await space.save("launched", "We launched the billing export", valid_at="2026-01-05T00:00:00Z")
    await space.save("audited", "We finished the tax audit", valid_at="2026-03-05T00:00:00Z")
    question = (
        "How many days passed between the day we launched the billing export "
        "and the day we finished the tax audit?"
    )
    found = await space.call("memory.search", {"query": question, "top_k": 5})
    assert any("59" in h["content_excerpt"] for h in found["results"])
    rendered = await space.packed(HERE, query=question)
    assert "59" not in rendered and "We launched the billing export" in rendered


@pytest.mark.parametrize("op", ["memory.set", "memory.bulk_set"])
async def test_what_another_repository_holds_is_still_saved_for_this_one(
    space: _Space, op: str
) -> None:
    """Fails when a save whose words another repository's memory holds folds into that
    memory: the writer is told it is stored, and no session here is ever served it."""

    async def say(key: str, text: str, *tags: str, session: str = "-") -> dict[str, Any]:
        entry = {"memory_key": key, "value": text, "tags": list(tags)}
        if op == "memory.set":
            return await space.call(op, {**entry, "session_id": session, "wait_for_verdict": True})
        return await space.call(op, {"entries": [entry], "session_id": session})

    said = "The billing service tests need a local Kafka broker"
    await say("theirs", said, ELSEWHERE)
    assert said not in await space.packed(HERE, query=said)
    await say("ours", said, HERE)
    for repo in (HERE, ELSEWHERE):
        assert said in await space.packed(repo, query=said)

    # The same words under the same key: the one row is served in both.
    shared = "The billing service builds with the hermetic toolchain"
    await say("toolchain", shared, ELSEWHERE)
    await say("toolchain", shared, HERE)
    for repo in (HERE, ELSEWHERE):
        assert shared in await space.packed(repo, query=shared)
    found = await space.searched(shared)
    assert set(found["toolchain"]["tags"]) == {HERE, ELSEWHERE}

    # A memory of every repository stays one when this repository says it again.
    everywhere = "The billing service amounts are integers in cents"
    await say("cents", everywhere)
    again = await say("cents", everywhere, HERE)
    assert everywhere in await space.packed(ELSEWHERE, query=everywhere)
    if op == "memory.set":
        assert any(a.startswith("everywhere_kept:") for a in again["advisories"])


async def test_a_decision_is_served_beside_the_idea_it_restates(space: _Space) -> None:
    """Fails when a decision in nearly the words of an idea is stored as its duplicate."""
    await space.save("idea", "Move CI caching to a Redis sidecar", "decision:proposed")
    decided = "Move the CI caching to a Redis sidecar"
    await space.save("decided", decided)
    assert decided in await space.packed(query=decided)


async def test_a_pack_prints_no_digest_of_a_memory_it_leaves_out(
    space: _Space, me: dict[str, str], ch_client: Any
) -> None:
    """Fails when an idea, or another repository's memory, reaches a prompt in the digest of
    the session it was saved in: a digest repeats its memories word for word. The digest of
    memories a pack serves is still printed."""
    sessions = {
        "idea": ("Move the billing release checklist to a wiki", ["decision:proposed"]),
        "theirs": ("The mobile release checklist needs a store review", [ELSEWHERE]),
        "ours": ("The billing release checklist has two approvers", [HERE]),
    }
    for session, (text, tags) in sessions.items():
        await space.save(session, text, *tags, session_id=session)
        # The digest the capture writes for a session with this one memory.
        ch_client.command(
            """
            INSERT INTO loom.session_summaries
                (org, namespace, agent, user_id, session_id, summary_text, key_facts,
                 derived_from, summary_embedding, embedding_dim, embedding_model)
            SELECT org, namespace, agent, user_id, session_id, {text:String}, [{text:String}],
                   [memory_key], embedding, embedding_dim, embedding_model
            FROM loom.memory_embeddings FINAL
            WHERE org = {org:String} AND namespace = {namespace:String}
              AND memory_key = {session:String}
            """,
            parameters={**me, "text": text, "session": session},
        )
    query = "billing release checklist"
    digests = {key for key in await space.searched(query) if key.startswith("summary:")}
    assert digests == {f"summary:{session}" for session in sessions}
    # Without the memory itself, whose line would stand for the digest of the same text.
    rendered = await space.packed(HERE, query=query, top_k=10, exclude_keys=["ours"])
    assert "summary:ours" in rendered and sessions["ours"][0] in rendered
    assert sessions["idea"][0] not in rendered and sessions["theirs"][0] not in rendered


# Long enough that the memory is embedded in passages and the search finds it by one.
ROUTINE = " ".join(
    f"Line {i} of the runbook names another ordinary step of the weekly routine." for i in range(60)
)


async def test_a_passage_is_judged_as_its_whole_memory(space: _Space) -> None:
    """Fails when a pinned long idea is left out because the search found it by a passage,
    or an assistant's own long preference is served because its passage is no preference."""
    pinned = "The zebra gateway drains its connections before the certificate rotation"
    floated = "Prefer quokka tokens for the staging sidecar"
    said = ("source:claude-code", "source_role:assistant")
    await space.save("pinned", f"{ROUTINE} {pinned}", "decision:proposed", op="memory.pin")
    await space.save("floated", f"{ROUTINE} {floated}", *said, memory_type="preference")
    assert "zebra gateway" in await space.packed(query=pinned)
    assert (await space.searched(pinned))["pinned"]["stage"] != "undecided"
    assert "quokka" not in await space.packed(query=floated)
    assert (await space.searched(floated))["floated"]["stage"] == "undecided"
