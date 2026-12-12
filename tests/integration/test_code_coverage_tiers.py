"""code.coverage names each language's tier and the source languages a namespace holds
only as text, from the stored rows: a Python and a C# file are read at the fast tier, and
the Elixir and Dart files the index read as text are listed in `text_languages` by the
`text_exts` count published with the coverage row, which a second reader takes from that
row."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.api.models_status import CodeCoverageInput
from server.code.app import index_status
from server.code.app.index.ingest import ingest_file
from server.code.store.index import CodeRepo
from server.core.ch import get_client
from server.embedding.fake import FakeNGramEmbedder
from server.settings import settings
from tests.integration._resources import unique_org

_FILES = {
    "src/app.py": b"def handler():\n    return 1\n",
    "lib/store.ex": b"defmodule Store do\n  def get(key), do: key\nend\n",
    "lib/repo.ex": b"defmodule Repo do\nend\n",
    "test/store_test.exs": b"defmodule StoreTest do\nend\n",
    "lib/cache.dart": b"int cache() => 1;\n",
    "lib/Legacy.DART": b"int legacy() => 2;\n",  # the extension is read lower-cased
    "src/Invoice.cs": b"class Invoice { decimal Total() => 0; }\n",
    "notes.txt": b"plain text, no language\n",
}


@pytest.mark.asyncio
async def test_coverage_names_tiers_and_text_languages(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("coverage-tiers"), "source"
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr(settings, "embedding_model", embedder.model_name)
    index_status.reset_repo_status_cache()
    await get_client().connect()
    for path, source in _FILES.items():
        await ingest_file(
            CodeRepo(),
            org,
            ns,
            path=path,
            source=source,
            commit_sha="a" * 40,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )
    out = await index_status.handle_code_coverage(CodeCoverageInput(org=org, namespace=ns))
    by_lang = {row.lang: row for row in out.languages}
    assert by_lang["python"].tier == "fast" and by_lang["python"].symbols_treesitter >= 1
    # the C# lane reads the class and its method
    assert by_lang["csharp"].tier == "fast" and by_lang["csharp"].symbols_treesitter == 2
    assert by_lang["text"].tier == "text_search_only" and by_lang["text"].files == 6
    want = [
        ("Elixir", [".ex", ".exs"], 3, "text_search_only", ""),
        ("Dart", [".dart"], 2, "text_search_only", ""),
    ]
    got = [(t.name, t.extensions, t.files, t.tier, t.next_step) for t in out.text_languages]
    assert got == want
    # the published row carries the count: another process reads it, not the tables

    async def _no_scan(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise AssertionError("the published row answers")

    index_status.reset_repo_status_cache()
    monkeypatch.setattr(CodeRepo, "coverage", _no_scan)
    again = await index_status.handle_code_coverage(CodeCoverageInput(org=org, namespace=ns))
    assert again.text_languages == out.text_languages
