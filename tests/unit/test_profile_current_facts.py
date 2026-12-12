"""The facts a profile is built from (`profile_sources.CURRENT_FACTS`), run on
clickhouse-local against the production table definition."""

from __future__ import annotations

import pytest

from server.memory.store.profile_sources import CURRENT_FACTS, STRUCTURED_TYPES
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run


def _decision(key: str, value: str, tags: str) -> str:
    """One active decision row of user u1; `tags` is an SQL array literal."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, content_sha256, version, tags) VALUES ('o', 'n', 'a', 'u1', '-', "
        f"'{key}', 'decision', '{value}', '{'a' * 64}', 1, {tags})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_current_facts_excludes_proposed() -> None:
    """A decision recorded as proposed was put forward, not chosen, so no profile reads
    it; a decided one is a standing fact."""
    rows = run(
        [
            ddl("memory"),
            _decision("build_tool", "Decided Bazel.", "['decision']"),
            _decision("docs_tool", "Proposed Sphinx.", "['decision', 'decision:proposed']"),
        ],
        f"SELECT memory_key FROM loom.memory FINAL WHERE {CURRENT_FACTS}",
        {"types": STRUCTURED_TYPES},
    )
    assert [r["memory_key"] for r in rows] == ["build_tool"]
