"""`memory.search` with `bodies="source"` serves each hit the passage of its own row, where
rows of one namespace share a key. In-process against the stores this run reaches; skips
without LOOM_CH_HOST."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.integration.test_ask_deep_evidence_rows import CITED, FACTS, KEY, QUESTION, TURNS
from tests.integration.test_ask_deep_evidence_rows import _remember as remember


async def test_each_hit_carries_the_passage_of_its_own_row() -> None:
    """Two users hold the key. A search that names neither serves both rows, each its own
    user's turn; one that names a user serves that user's alone."""
    from server.core.ch import get_client
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.handler import handle_memory_search

    await get_client().connect()
    org, ns = unique_org("source-rows"), f"source-rows-{os.urandom(3).hex()}"
    for user in TURNS:
        await remember(org, ns, user, *CITED)

    async def served(**asked: Any) -> dict[str, str]:
        """The text of each user's hit on the key."""
        search = MemorySearchInput(org=org, namespace=ns, query=QUESTION, auto_touch=False, **asked)
        found = (await handle_memory_search(search)).results
        return {h._row_identity[1]: h.content_excerpt for h in found if h.memory_key == KEY}

    async def both_rows_served() -> bool:
        return set(await served()) == set(FACTS)

    await eventually(both_rows_served, description="both users' rows searchable")
    assert await served(bodies="source") == TURNS
    assert await served(bodies="source", agent="a") == TURNS
    for user, turn in TURNS.items():
        assert await served(bodies="source", user_id=user) == {user: turn}


async def test_records_and_hits_that_share_a_key_carry_their_own_memorys_passage() -> None:
    """One user holds the key under two agents and in two namespaces. A record serves the
    memory it cites, under any key but only in the record's namespace, else its writer's row
    of its own key."""
    from server.core.ch import get_client
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.payload import _expand_source_bodies

    await get_client().connect()
    org, suffix = unique_org("source-hits"), os.urandom(3).hex()
    home, away = f"source-home-{suffix}", f"source-away-{suffix}"
    turns = {ns: f"I said this in {ns}" for ns in (home, away)}
    ids = {ns: await remember(org, ns, "alice", *CITED, turn=turn) for ns, turn in turns.items()}
    bobs = await remember(org, home, "bob", *CITED)
    flat, planned = "The flat is on the third floor", "Book the trip back to Lisbon"
    await remember(org, home, "bob", *CITED, key="flat", turn=flat)
    await remember(org, home, "alice", *CITED, fact="Plans trips", turn=planned, agent="b")

    def hit(key: str, ns: str = home, **names: Any) -> Any:
        return SimpleNamespace(
            memory_key=key, namespace=ns, content_excerpt="the fact", score_components={}, **names
        )

    hits = {
        "home": hit(KEY, _row_identity=("a", "alice", "-")),
        "agent": hit(KEY, _row_identity=("b", "alice", "-")),
        "away": hit(KEY, away, _row_identity=("a", "alice", "-")),
        "cites": hit("lease", source="record", _record_parent=(bobs, "a", "alice", "-")),
        "cites away": hit("rent", source="record", _record_parent=(ids[away], "a", "bob", "-")),
        "writer": hit("flat", source="record", _record_parent=("", "a", "bob", "-")),
        "no row": hit("flat", source="record", _record_parent=("", "a", "alice", "-")),
    }
    search = MemorySearchInput(org=org, namespace=home, query=QUESTION, bodies="source")
    assert await _expand_source_bodies(list(hits.values()), search) == (5, 0)
    assert {name: h.content_excerpt for name, h in hits.items()} == {
        "home": turns[home],
        "agent": planned,
        "away": turns[away],
        "cites": TURNS["bob"],
        "cites away": "the fact",
        "writer": flat,
        "no row": "the fact",
    }
