"""memory.search's entity-summary leg: the summary plane's vocabulary and
its identity scoping."""

from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_summary_vocabulary_is_the_summary_plane_alone() -> None:
    from server.memory.app.retrieval import summaries as MS

    class _SCH:
        async def query_all(self, sql: str, params=None):
            assert "entity_communities" not in sql
            return [{"e": "community:caroline"}]

    MS._SUMMARY_ENTITY_CACHE.clear()
    assert await MS.summary_entities_present(_SCH(), "o", ["n"]) == frozenset(
        {"community:caroline"}
    )
    MS._SUMMARY_ENTITY_CACHE.clear()


@pytest.mark.asyncio
async def test_a_vocabulary_read_under_a_readable_shadow_is_kept_for_no_other_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the vocabulary read under a scope that reads a shadow's label sets is
    kept: a reader whose scope reads no shadow would be served the shadow's entities."""
    from server.core import label_scope, naming
    from server.core.label_scope import LabelScope
    from server.memory.app.retrieval import summaries as MS

    reads_shadow = True

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        shadows = {naming.shadow_of(t): (7,) for t in targets or ()} if reads_shadow else {}
        return LabelScope(targets=targets, shadows=shadows)

    class _SCH:
        reads = 0

        async def query_all(self, sql: str, params: dict[str, object]) -> list[dict[str, str]]:
            self.reads += 1
            shadow = naming.shadow_of("n") in params.values()
            return [{"e": "alice"}] + ([{"e": "shadow-only"}] if shadow else [])

    monkeypatch.setattr(label_scope, "_loader", loader)
    ch = _SCH()
    MS._SUMMARY_ENTITY_CACHE.clear()
    try:
        assert await MS.summary_entities_present(ch, "o", ["n"]) == {"alice", "shadow-only"}
        reads_shadow = False
        assert await MS.summary_entities_present(ch, "o", ["n"]) == {"alice"}
        # The plain scope's read is kept for every reader of the namespace.
        assert await MS.summary_entities_present(ch, "o", ["n"]) == {"alice"}
        assert ch.reads == 2
    finally:
        MS._SUMMARY_ENTITY_CACHE.clear()


@pytest.mark.asyncio
async def test_entity_summary_leg_admits_shared_rows_for_a_named_agent() -> None:
    from server.memory.app import retrieval as MS

    class _RCH:
        def __init__(self) -> None:
            self.sql, self.params = "", {}

        async def query_all(self, sql: str, params=None):
            self.sql, self.params = sql, params or {}
            return []

    ch = _RCH()
    await MS.fetch_entity_summaries(
        ch,
        org="o",
        namespace="n",
        agent="locomo-bench",
        user_id=None,
        query_vec=[0.1],
        embedding_model="m",
        entity_filter=["caroline"],
        n=5,
    )
    assert "agent IN ({agent:String}, '*')" in ch.sql and ch.params["agent"] == "locomo-bench"
    assert ch.params["uid"] == "-"
