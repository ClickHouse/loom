"""The provenance example of docs/guides/migrate-agent-framework.md
(`answer_with_citations`) run as shipped against the server under test.

A support thread whose one author is a person P is read under a bot's run. The bot stores
an answer quoting P with the thread as its citation, and another quoting P from another
client with only the run that read it. P's person erasure lists the first as quoting P,
reached through the thread it cites, ends it and redacts every version of it; the second
is in no list and no count, and stays. The receipt carries the fixed words for a namespace
admin's view and the line on how derived records are judged. Another org's admin of a
namespace of the same name previewing P finds nothing of this org.

Skips without LOOM_BASE_URL and LOOM_CH_HOST."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from loom import Agent
from loom.erasure import speaker_request_from_preview

from server.erasure.domain.scope_sentences import DERIVED_LINE, SCOPE_SENTENCES
from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from tests.integration import _in_process, _speakers
from tests.integration._eventually import eventually
from tests.integration._migration_guide import served_call
from tests.integration._resources import unique_org
from tests.unit._migration_example import load_example

pytestmark = pytest.mark.slow

example = load_example("migrate_agent_framework_provenance")

P = Participant("Rae Lind", "rae.lind@acme.test", "U0RAELIND")
QUOTE = "The export job retries a failed upload three times before it pages anyone on call."
LATER = "I will move the retry window to five minutes after the next release."
ANSWER = f"From the support thread: {QUOTE}"
# Quotes P too, in other words around the quote: the same text would merge into the first.
RUN_ONLY_ANSWER = f"Asked in the support channel: {QUOTE}"
AGENT = "answers"
WITH_CITATIONS = "answers/with-citations"
RUN_ONLY = "answers/run-only"
_VERSIONS = (
    "SELECT count() FROM loom.memory_versions"
    " WHERE org = {org:String} AND memory_key IN {keys:Array(String)}"
)
# The versions of a key that still hold their text: an erased version is redacted or gone.
_TEXT_LEFT = (
    "SELECT count() FROM loom.memory_versions"
    " WHERE org = {org:String} AND memory_key = {key:String}"
    " AND redacted_at IS NULL AND value != ''"
)
_EDGES = (
    "SELECT count() FROM loom.operator_edges FINAL"
    " WHERE org = {org:String} AND relation = 'derived_from' AND to_key = {uri:String}"
    " AND tombstoned_at IS NULL"
)


async def _thread(org: str, ns: str) -> str:
    """P's thread in a chat source of `ns`, as the source's sync writes it; its address."""
    async with _in_process.stores():
        chat = _speakers.source(org, ns, "support-chat", "slack")
        await sources_store.insert_source(chat)
        return await _speakers.thread(
            chat, "#support thread", [(P.name, QUOTE), (P.name, LATER)], [P]
        )


async def _answers(url: str, writer: str, org: str, ns: str, uri: str) -> None:
    """The answer with its citation, written under the run that read the thread, then
    another from another client with that run alone."""
    async with Agent(org, ns, AGENT, api_key=writer, base_url=url, auto_run=False) as agent:
        run_id = (await agent.client.run.begin({"goal": "answer a support question"}))["run_id"]
        got = await agent.client.knowledge.get({"source_uri": uri}, run_id=run_id)
        assert got["found"], got
        cited = await example.answer_with_citations(
            agent, memory_key=WITH_CITATIONS, answer=ANSWER, cited=[(ns, uri)], run_id=run_id
        )
    assert cited["label_checked"] is True
    # No run header and no `derived_from`: the row records only the run it came from.
    async with Agent(org, ns, AGENT, api_key=writer, base_url=url, auto_run=False) as other:
        run_only = await other.client.memory.set(
            {"memory_key": RUN_ONLY, "value": RUN_ONLY_ANSWER, "derived_from_run": run_id}
        )
    assert run_only["label_checked"] is True and not run_only.get("merged_into_key"), run_only


def _seeded(ch: Any, org: str, uri: str) -> Callable[[], Any]:
    """Whether ClickHouse holds both answers and the edge to the thread: under the Postgres
    authority a preview reads the rows once ClickHouse holds them."""

    async def held() -> bool:
        stored = ch.query(_VERSIONS, parameters={"org": org, "keys": [WITH_CITATIONS, RUN_ONLY]})
        edges = ch.query(_EDGES, parameters={"org": org, "uri": uri})
        return bool(stored.result_rows[0][0] >= 2 and edges.result_rows[0][0] >= 1)

    return held


def _versions_erased(ch: Any, org: str, key: str) -> Callable[[], Any]:
    """Whether no version of `key` that ClickHouse holds in `org` still holds its text."""

    async def erased() -> bool:
        left = ch.query(_TEXT_LEFT, parameters={"org": org, "key": key})
        return bool(left.result_rows[0][0] == 0)

    return erased


def _preview_request(org: str, ns: str) -> dict[str, Any]:
    identifiers = {"emails": [P.email], "slack_user_ids": [P.store_id]}
    return {"org": org, "namespaces": [ns], "identifiers": identifiers}


async def _finished(server: httpx.AsyncClient, admin: str, org: str, erasure_id: str) -> Any:
    async def ended() -> Any:
        status = await served_call(
            server, admin, "erasure.status", {"org": org, "erasure_id": erasure_id}
        )
        return status if status.get("status") in ("completed", "failed", "abandoned") else None

    return await eventually(ended, max_wait=420, interval=2, description="the erasure's end")


async def test_an_answer_with_its_citations_is_erased_with_its_author_and_one_with_only_its_run_is_not_found(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    url = control_plane_url
    org, ns = unique_org("mig-guide-provenance"), f"support-{uuid.uuid4().hex[:8]}"
    uri = await _thread(org, ns)
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="answer-bot")
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    await _answers(url, writer, org, ns, uri)
    await eventually(_seeded(ch_client, org, uri), description="the answers and the edge")

    async with httpx.AsyncClient(base_url=url, timeout=90) as server:
        request = _preview_request(org, ns)
        answer = await served_call(server, admin, "erasure.speaker_preview", request)
        [block] = answer["namespaces"]
        assert uri in {d["source_uri"] for d in block["documents"]}
        listed = {(r["kind"], r["key"]): r for r in block["derived_rows"]}
        assert set(listed) == {("memory", WITH_CITATIONS)}, listed
        row = listed["memory", WITH_CITATIONS]
        assert (row["basis"], row["path"]) == ("quotes", f"derived_from {uri}")
        assert (block["derived_more"], block["derived_outside_scope"]) == (0, 0)

        body = speaker_request_from_preview(
            {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-7"
        )
        started = await served_call(server, admin, "erasure.request", {"org": org, **body})
        status = await _finished(server, admin, org, started["erasure_id"])
        assert (status["status"], status["residue_count"]) == ("completed", 0), status

        # The cited answer is gone: the erasure ends it with a tombstone and redacts every
        # version up to it, which its history lists with no text. The run-only one stays
        # as written.
        key = {"org": org, "namespace": ns, "agent": AGENT}
        gone = await served_call(server, admin, "memory.get", {**key, "memory_key": WITH_CITATIONS})
        assert gone["found"] is False
        await eventually(
            _versions_erased(ch_client, org, WITH_CITATIONS),
            max_wait=60,
            description="every version of the cited answer erased",
        )
        history = await served_call(
            server, admin, "memory.history", {**key, "memory_key": WITH_CITATIONS}
        )
        assert history["rows"] and all(r["redacted_at"] for r in history["rows"]), history
        assert QUOTE not in json.dumps(history)
        kept = await served_call(server, admin, "memory.get", {**key, "memory_key": RUN_ONLY})
        assert (kept["found"], kept["value"]) == (True, RUN_ONLY_ANSWER)
        assert status["scope_sentence"] == SCOPE_SENTENCES["namespace_admin"]
        assert status["derived_line"] == DERIVED_LINE

        # Another org's admin of a namespace of the same name finds nothing of this org.
        other = unique_org("mig-guide-provenance")
        outsider = mint_test_token(org=other, namespaces=[ns], roles=["admin"], subject="ada")
        elsewhere = await served_call(
            server, outsider, "erasure.speaker_preview", _preview_request(other, ns)
        )
        for found in elsewhere["namespaces"]:
            assert (found["documents"], found["derived_rows"]) == ([], [])
