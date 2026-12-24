"""The deep pass of memory.ask opens the turns of the rows its search served, where two
users of one namespace hold a row under the same key. In-process against the stores this
run reaches; skips without LOOM_CH_HOST. The model is a fake that records its prompts."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

KEY = "profile/home-city"
QUESTION = "Which city does the user live in?"
TURNS = {
    "alice": "I moved to Lisbon in March, near the river",
    "bob": "I moved to Oslo in May, above the bakery",
}
# Worded differently on purpose: two facts of one sentence shape are read as one fact
# restated, and only the later one is kept.
FACTS = {
    "alice": "The user's home city is Lisbon",
    "bob": "Oslo has been home city for the user since the bakery flat",
}


class _RecordingLLM:
    provider = "fake"
    model = "fake-llm"

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def complete(self, system: str, user: str, max_tokens: int = 0, **_: Any) -> Any:
        self.prompts.append(user)
        return SimpleNamespace(text=f"The user lives there [{KEY}].")


async def _remember(org: str, ns: str, user: str, support_type: str, span: int) -> None:
    """One user's fact under the shared key, linked to the turn it came from, then revised:
    the revision keeps the row's id, so the link still names it."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.evidence import EvidenceInput, link_belief_sources, write_evidence_rows
    from server.memory.app.write import handle_memory_set

    who: dict[str, str] = {"org": org, "namespace": ns, "agent": "a", "user_id": user}
    fact = MemorySetInput(**who, memory_key=KEY, value=f"Not settled: {FACTS[user]}")
    written = await handle_memory_set(fact)
    [turn] = await write_evidence_rows([EvidenceInput(**who, role="user", content=TURNS[user])])
    await link_belief_sources(
        org=org,
        namespace=ns,
        memory_links=[(KEY, str(written.memory_id))],
        evidence_ids=[turn.evidence_id],
        evidence_spans_by_memory_key={KEY: [(turn.evidence_id, 0, span)]},
        support_type=support_type,
    )
    await handle_memory_set(fact.model_copy(update={"value": FACTS[user]}))


async def test_an_ask_opens_the_turns_of_the_rows_it_serves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.llm.client as llm_client
    from server.core.ch import get_client
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.ask.handler import handle_memory_ask
    from server.memory.app.search.handler import handle_memory_search

    await get_client().connect()
    org, ns = unique_org("deep-rows"), f"deep-rows-{os.urandom(3).hex()}"
    await _remember(org, ns, "alice", "window", 0)
    await _remember(org, ns, "bob", "extracted_from", 20)

    async def both_rows_served() -> bool:
        search = MemorySearchInput(org=org, namespace=ns, query=QUESTION, auto_touch=False)
        found = (await handle_memory_search(search)).results
        return all(any(f'"{fact}"' in h.content_excerpt for h in found) for fact in FACTS.values())

    await eventually(both_rows_served, description="both users' rows searchable")

    async def opened(**who: str) -> set[str]:
        """The users whose turn the model was given."""
        llm = _RecordingLLM()
        monkeypatch.setattr(llm_client, "get_llm_client", lambda: llm)
        out = await handle_memory_ask(
            MemoryAskInput(
                org=org,
                namespace=ns,
                agent="*",
                query=QUESTION,
                depth="raw",
                deep_select="top",
                decompose="off",
                **who,
            )
        )
        assert out.deep_fired and out.deep_keys == [KEY]
        return {user for user, turn in TURNS.items() if any(turn in p for p in llm.prompts)}

    # No token bounds these asks: the request alone names the user.
    assert await opened(user_id="alice") == {"alice"}
    assert await opened(user_id="bob") == {"bob"}
    # Both rows are served, and each opens its own turns: a cited turn of one row does not
    # stand in for the other row's window.
    assert await opened() == {"alice", "bob"}
