"""A connection can supply an indexed chunk absent from both search legs."""

from __future__ import annotations

from typing import Any

import pytest

from tests.integration._resources import unique_org


@pytest.mark.asyncio
async def test_live_parser_neighbors_can_supply_an_unmatched_helper(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_search import CodeSearchInput
    from server.code.app.index.ingest import ingest_file
    from server.code.app.search import connectivity
    from server.code.app.search.handler import handle_code_search
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    # Measure the graph limit separately. A loaded integration runner can take longer
    # than the serving deadline even for a single point read.
    monkeypatch.setattr(connectivity, "_MAX_SECONDS", 10)
    org, ns = unique_org("search-graph"), "src"
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    client = get_client()
    await client.connect()
    try:
        repo = CodeRepo()
        await ingest_file(
            repo,
            org,
            ns,
            path="src/app.py",
            source=(
                b"def normalize(x):\n    return x.strip()\n\n"
                b"def handler(x):\n    return normalize(x)\n\n"
                b"def writer(x):\n    return normalize(x)\n"
            ),
            commit_sha="a" * 40,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )
        await repo.set_state(org, ns, "git_head", "a" * 40)
        request = CodeSearchInput(
            org=org,
            namespace=ns,
            query="handler writer",
            top_k=3,
            legs="lexical",
            fresh=True,
            annotate=False,
            include_lessons=False,
            deadline_ms=0,
            rerank="none",
            embedding_model=embedder.model_name,
        )
        plain = await handle_code_search(request)
        assert {u.symbol for u in plain.results} == {"src.app::handler", "src.app::writer"}, plain
        connected = await handle_code_search(request.model_copy(update={"connectivity": "support"}))
        assert not connected.partial, connected
        assert 0 < connected.retrieval_work["connectivity_reads"] <= 16
        assert connected.retrieval_work["connectivity_edges"] == 2
        assert {u.symbol for u in connected.results[:2]} == {"src.app::handler", "src.app::writer"}
        assert connected.results[2].via == "connectivity"
        assert connected.results[2].symbol == "src.app::normalize"
        assert "x.strip()" in connected.results[2].body
    finally:
        await client.disconnect()
