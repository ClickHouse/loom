"""`loom code describe --prefix` describes one area of the repository.

The PageRank ranking is read within the prefix, the files under it that have
no file summary yet follow in path order, and `--top-pct` cuts that list;
without `--prefix` the selection is unchanged.
"""

from __future__ import annotations

import argparse
import asyncio
from typing import Any
from unittest.mock import patch

from server.cli import code_maintenance as cm

RANKED = ["src/core/a.py", "src/auth/login.py", "src/auth/token.py", "docs/x.py"]
LIVE = ["src/auth/login.py", "src/auth/session.py", "src/auth/token.py"]


class _Repo:
    def __init__(self) -> None:
        self.prefixes: list[str] = []
        self.described: list[str] = []

    async def top_summaries(
        self, _org: str, _ns: str, _model: str, *, module_prefix: str = "", limit: int = 40
    ) -> list[dict[str, Any]]:
        self.prefixes.append(module_prefix)
        return [{"scope_path": p} for p in RANKED if p.startswith(module_prefix)]

    async def live_paths_under(
        self, _org: str, _ns: str, prefix: str, limit: int = 64
    ) -> list[str]:
        return [p for p in LIVE if p.startswith(prefix)]

    async def live_chunks_for_path(self, _org: str, _ns: str, path: str, _m: str) -> list[Any]:
        self.described.append(path)
        return []  # nothing pending: the selection is what this test reads


class _Embedder:
    model_name = "m"


def _run(**kw: Any) -> _Repo:
    repo = _Repo()
    args = argparse.Namespace(
        top_pct=100.0,
        suffix="",
        prefix="",
        concurrency=2,
        limit=0,
        max_usd=0.0,
        org="o",
        namespace="n",
    )
    for k, v in kw.items():
        setattr(args, k, v)

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    with (
        patch.object(cm, "connect_code_plane", _noop),
        patch.object(cm, "_identity", lambda _a: ("o", "n")),
        patch.object(cm, "_compact_after_bulk", _noop),
        patch.object(cm, "_note", lambda **_: None),
        patch("server.code.store.index.CodeRepo", lambda: repo),
        patch("server.core.ch.get_client", lambda: None),
        patch("server.embedding.embedder.get_embedder", _Embedder),
        patch("server.llm.client.get_llm_client", lambda: None),
    ):
        assert asyncio.run(cm._describe(args)) == 0
    return repo


def test_prefix_ranks_within_the_area_then_adds_its_unsummarized_files() -> None:
    repo = _run(prefix="src/auth/")
    assert repo.prefixes == ["src/auth/"]
    assert sorted(repo.described) == [
        "src/auth/login.py",
        "src/auth/session.py",
        "src/auth/token.py",
    ]


def test_top_pct_cuts_the_area_list_ranked_files_first() -> None:
    repo = _run(prefix="src/auth/", top_pct=50.0)
    assert repo.described == ["src/auth/login.py"]


def test_without_a_prefix_the_ranking_alone_is_cut() -> None:
    repo = _run(top_pct=50.0)
    assert repo.prefixes == [""]
    assert sorted(repo.described) == ["src/auth/login.py", "src/core/a.py"]
