"""A repository's store with real members, for the integration tests of its guarantees.

`build` registers a store and `n` members (unpinned), and indexes into each member, through
the ingest path a member writes with, one file every member holds and one of its own. The
reads (`code.search`, `code.grep`, `code.read`) are the ops' own handlers.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import pytest

from server.code.api.models_grep import CodeGrepInput
from server.code.api.models_read import CodeReadInput
from server.code.api.models_search import CodeSearchInput
from server.code.app import read
from server.code.app.grep import handle_code_grep
from server.code.app.index import id_seed, repo_registry
from server.code.app.index.ingest import ingest_file
from server.code.app.search.handler import handle_code_search
from server.code.domain.index import stores
from server.code.store.index import CodeRepo
from server.core.ch import get_client
from server.embedding.fake import FakeNGramEmbedder
from server.settings import settings
from tests.integration._store_registry import seed_registry

SHARED_PATH = "src/shared.py"
SHARED = b"def shared_helper():\n    return 'sharednugget'\n"
COMMIT = "a" * 40


def tag(ns: str) -> str:
    return ns.rsplit("-", 1)[-1]


def own_file(ns: str) -> tuple[str, bytes]:
    return (
        f"src/own_{tag(ns)}.py",
        f"def only_{tag(ns)}():\n    return 'ownnugget{tag(ns)}'\n".encode(),
    )


@dataclass
class World:
    org: str
    store: str
    members: list[str]
    repo: CodeRepo
    ch: Any
    embedder: FakeNGramEmbedder


async def build(org: str, n: int) -> World:
    """Register the store and `n` unpinned members and index them. The caller has made
    members eligible (or left the org rule to decide) and turned the code ops on."""
    await get_client().connect()
    suffix = os.urandom(3).hex()
    store = "crs-" + os.urandom(12).hex()
    members = [f"code-{suffix}-{t}" for t in ("a", "b", "c")][:n]
    repo = CodeRepo()
    head = {"org": org, "namespace": store, "row_kind": "repository", "store": store}
    await seed_registry(
        repo,
        [
            {
                **head,
                "repository": store,
                "id_seed": members[0],
                "trunk_namespace": members[0],
                "active": True,
            }
        ]
        + [
            {
                **head,
                "namespace": ns,
                "row_kind": "member",
                "repository": store,
                "id_seed": "",
                "trunk_namespace": "",
                "active": True,
            }
            for ns in members
        ],
    )
    assert await repo_registry.read_stores()
    id_seed.reset()
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    for ns in members:
        for path, body in ((SHARED_PATH, SHARED), own_file(ns)):
            await ingest_file(
                repo,
                org,
                ns,
                path=path,
                source=body,
                commit_sha=COMMIT,
                embedding_model=embedder.model_name,
                embedder=embedder,
            )
        # A settled index: a member publishes into its store only from one that has a head.
        await repo.set_state(org, ns, "git_head", COMMIT)
    await repo.recompute_store_stats(org, store, members)
    return World(org, store, members, repo, get_client(), embedder)


def reset() -> None:
    stores.set_store_rows([])
    id_seed.reset()


def search_input(w: World, ns: str, query: str) -> CodeSearchInput:
    return CodeSearchInput(
        org=w.org,
        namespace=ns,
        query=query,
        top_k=10,
        legs="lexical",
        fresh=True,
        include_lessons=False,
        deadline_ms=0,
        rerank="none",
        embedding_model=w.embedder.model_name,
    )


async def reads(w: World, ns: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What `ns` answers to the three read ops: the units and paths each finds, and the text
    `code.read` returns for the shared file and the member's own."""

    async def mirror(_cfg: Any) -> str:
        return "local-mirror"

    async def show_file(_dir: str, _rev: str, path: str, *, max_bytes: int) -> bytes:
        return {SHARED_PATH: SHARED, **dict(own_file(m) for m in w.members)}[path]

    monkeypatch.setattr(read, "present_dir", mirror)
    monkeypatch.setattr(read.gitrepo, "show_file", show_file)
    searched = {}
    for needle in ("sharednugget", "ownnugget" + tag(ns)):
        found = await handle_code_search(search_input(w, ns, needle))
        searched[needle] = [(u.path, u.unit_id) for u in found.results]
    grepped = {}
    for needle in ("sharednugget", "ownnugget"):
        found = await handle_code_grep(CodeGrepInput(org=w.org, namespace=ns, pattern=needle))
        grepped[needle] = sorted({m["path"] for m in found.matches})
    own_path = own_file(ns)[0]
    out = await read.handle_code_read(
        CodeReadInput(org=w.org, namespace=ns, ranges=[f"{SHARED_PATH}:1-2", f"{own_path}:1-2"])
    )
    return {
        "search": searched,
        "grep": grepped,
        "read": [(r.path, r.status, "".join(win.text for win in r.windows)) for r in out.results],
    }


def assert_serves(got: dict[str, Any], ns: str) -> None:
    """`ns` finds the shared file and its own through every op, and nothing of a sibling's."""
    own_path = own_file(ns)[0]
    assert {p for p, _ in got["search"]["sharednugget"]} == {SHARED_PATH}
    assert {p for p, _ in got["search"]["ownnugget" + tag(ns)]} == {own_path}
    assert got["grep"]["sharednugget"] == [SHARED_PATH]
    assert got["grep"]["ownnugget"] == [own_path]
    assert [(p, s) for p, s, _ in got["read"]] == [
        (SHARED_PATH, "complete"),
        (own_path, "complete"),
    ]
    assert "sharednugget" in got["read"][0][2] and "ownnugget" + tag(ns) in got["read"][1][2]


async def store_ids(w: World, table: str = "loom.code_chunks") -> set[str]:
    rows = await w.ch.query_all(
        f"SELECT chunk_id FROM {table} FINAL WHERE org = {{o:String}} AND namespace = {{s:String}}"
        " AND tombstoned_at IS NULL",
        {"o": w.org, "s": w.store},
    )
    return {str(r["chunk_id"]) for r in rows}


async def named_ids(w: World, ns: str) -> set[str]:
    rows = await w.ch.query_all(
        "SELECT chunk_id FROM loom.code_chunk_members FINAL WHERE org = {o:String}"
        " AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": w.org, "n": ns},
    )
    return {str(r["chunk_id"]) for r in rows}


async def own_ids(w: World, ns: str) -> set[str]:
    """The chunk rows `ns` holds in its own namespace (a pinned member's read path)."""
    rows = await w.ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE org = {o:String}"
        " AND namespace = {n:String} AND tombstoned_at IS NULL",
        {"o": w.org, "n": ns},
    )
    return {str(r["chunk_id"]) for r in rows}
