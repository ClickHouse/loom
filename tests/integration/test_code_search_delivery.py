"""The live file row verifies an inline range only at the current Git head."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration._resources import unique_org


@pytest.mark.asyncio
async def test_visible_range_uses_live_blob_and_line_count(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_search import CodeDeliveredRange
    from server.code.app.index.ingest import ingest_file
    from server.code.app.search import delivery
    from server.code.app.search.state import CodeSearchResult, _SearchState
    from server.code.app.search.window import _order_window
    from server.code.domain.git_blob import blob_sha
    from server.code.domain.units import CodeUnit
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    # Exercise real index metadata with a fixed score gap independent of corpus statistics.
    monkeypatch.setattr(delivery, "_MAX_SECONDS", 10)
    org, ns = unique_org("search-lines"), "src"
    source = b"def total(items):\n    return sum(items)\n"
    path, head = "src/price.py", "a" * 40
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    client = get_client()
    await client.connect()
    try:
        repo = CodeRepo()
        await ingest_file(
            repo,
            org,
            ns,
            path=path,
            source=source,
            commit_sha=head,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )
        await repo.set_state(org, ns, "git_head", head)
        units = [
            CodeUnit(unit_id="a", path=path, start_line=1, end_line=2, score=1),
            CodeUnit(unit_id="b", path="src/tax.py", start_line=1, end_line=2, score=0.97),
        ]
        hint = CodeDeliveredRange(
            path=path, start_line=1, end_line=2, commit=head, blob_sha=blob_sha(source)
        )

        async def first(r: CodeDeliveredRange) -> str:
            result = CodeSearchResult()
            st = _SearchState(
                result, result.retrieval_work, "model", None, False, "hybrid", "hybrid", True, True
            )
            ranked = await _order_window(
                repo,
                org,
                ns,
                st,
                units,
                query="how is price computed",
                top_k=1,
                path_prefix="",
                sort_by="score",
                min_fan_in=0,
                exclude_unit_ids=None,
                delivered_ranges=[r],
            )
            return ranked[0].path

        assert await first(hint) == "src/tax.py"
        assert await first(hint.model_copy(update={"blob_sha": "b" * 40})) == path
        assert await first(hint.model_copy(update={"end_line": 100})) == path
        await repo.set_state(org, ns, "git_head", "c" * 40)
        assert await first(hint) == path
    finally:
        await client.disconnect()
