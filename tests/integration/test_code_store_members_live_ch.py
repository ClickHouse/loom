"""Two members of one multi-branch repository read their own content through its store.

The store holds each chunk once. Member `main` names the shared chunk at lines 1-2 and
a chunk of its own; member `dev` names the same shared chunk at lines 11-12 and a chunk
of its own. Every read that adds the member filter returns each member its own chunks,
with its own lines, and never a sibling's (server/code/store/index/content_store.py).

A namespace with content of its own that holds what `dev` holds, at `dev`'s lines,
answers every one of these reads byte for byte as `dev` does: the parity of the two
layouts.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from server.code.domain.index import stores
from server.code.domain.search_scope import SearchScope
from server.code.store.index import CodeRepo, content_store
from server.core.ch import get_client
from server.settings import settings
from tests.integration._resources import unique_org

_MEMBER_ELIGIBLE = content_store.member_eligible
STORE = "crs-" + "c" * 24
MAIN, DEV, SOLO = "widgets-main", "widgets-dev", "widgets-solo"
MODEL = "m"
PATH = "a.py"

SHARED = "def shared():\n    return 41\n"
MAIN_ONLY = "def main_only():\n    return 'needle main'\n"
DEV_ONLY = "def dev_only():\n    return 'needle dev'\n"

IDS = {name: uuid.uuid4() for name in ("shared", "main_only", "dev_only")}
TEXT = {"shared": SHARED, "main_only": MAIN_ONLY, "dev_only": DEV_ONLY}
# (scope, start_line, end_line) each namespace names. The store row carries the first
# writer's lines, which no member reads.
LINES = {
    MAIN: [("shared", 1, 2), ("main_only", 4, 5)],
    DEV: [("dev_only", 1, 2), ("shared", 11, 12)],
}
STORE_LINES = {"shared": (1, 2), "main_only": (4, 5), "dev_only": (4, 5)}
COMMIT = {MAIN: "a" * 40, DEV: "b" * 40, SOLO: "b" * 40, STORE: "f" * 40}


def _vector(seed: int) -> list[float]:
    vec = [0.0] * settings.embedding_dim
    vec[seed] = 1.0
    return vec


VECTORS = {"shared": _vector(0), "main_only": _vector(1), "dev_only": _vector(2)}


def _chunk(org: str, ns: str, scope: str, start: int, end: int) -> list[Any]:
    text = TEXT[scope]
    return [
        org,
        ns,
        MODEL,
        PATH,
        IDS[scope],
        "function",
        scope,
        start,
        end,
        text,
        hashlib.sha256(text.encode()).hexdigest(),
        " ".join(sorted(set(text.replace("(", " ").replace(")", " ").split()))),
        VECTORS[scope],
        settings.embedding_dim,
        COMMIT[ns],
        1,
    ]


CHUNK_COLUMNS = [
    "org",
    "namespace",
    "embedding_model",
    "path",
    "chunk_id",
    "kind",
    "scope",
    "start_line",
    "end_line",
    "content",
    "content_hash",
    "lexemes",
    "embedding",
    "embedding_dim",
    "indexed_commit",
    "version",
]


@pytest.fixture
def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    name = unique_org("store-members")
    store_rows = [_chunk(name, STORE, s, *STORE_LINES[s]) for s in TEXT]
    solo_rows = [_chunk(name, SOLO, s, start, end) for s, start, end in LINES[DEV]]
    ch_client.insert("loom.code_chunks", store_rows + solo_rows, column_names=CHUNK_COLUMNS)
    # The file rows a line-ending literal joins the chunks to, by path and commit.
    ch_client.insert(
        "loom.code_files",
        [[name, ns, PATH, "python", 20, COMMIT[ns]] for ns in (DEV, SOLO)],
        column_names=["org", "namespace", "path", "lang", "loc", "indexed_commit"],
    )
    ch_client.insert(
        "loom.code_chunk_members",
        [
            [name, ns, STORE, PATH, IDS[s], "function", start, end, COMMIT[ns], 1]
            for ns, held in LINES.items()
            for s, start, end in held
        ],
        column_names=[
            "org",
            "namespace",
            "store",
            "path",
            "chunk_id",
            "kind",
            "start_line",
            "end_line",
            "indexed_commit",
            "version",
        ],
    )
    stores.set_store_rows(
        [{"org": name, "namespace": STORE, "row_kind": "repository", "active": True}]
        + [
            {
                "org": name,
                "namespace": ns,
                "row_kind": "member",
                "repository": STORE,
                "store": STORE,
                "active": True,
            }
            for ns in (MAIN, DEV)
        ]
    )

    async def eligible(org: str, ns: str) -> bool:
        return True

    monkeypatch.setattr(content_store, "member_eligible", eligible)
    try:
        yield name
    finally:
        stores.set_store_rows([])
        for table in ("loom.code_chunks", "loom.code_chunk_members", "loom.code_files"):
            for ns in (STORE, MAIN, DEV, SOLO):
                ch_client.command(
                    f"ALTER TABLE {table} DELETE WHERE org = {{o:String}} AND namespace = {{n:String}}"
                    " SETTINGS mutations_sync = 2",
                    parameters={"o": name, "n": ns},
                )


def _held(rows: list[dict[str, Any]]) -> list[tuple[str, int, int]]:
    return sorted((str(r["scope"]), int(r["start_line"]), int(r["end_line"])) for r in rows)


def _texts(rows: list[dict[str, Any]]) -> set[str]:
    return {str(r["content"]) for r in rows}


async def _reads(repo: CodeRepo, org: str, ns: str) -> dict[str, Any]:
    """Every chunk read the member filter is added to, as this namespace answers it."""
    return {
        "live_chunks": _held(await repo.live_chunks_for_path(org, ns, PATH, MODEL)),
        "chunks_of_path": [
            (int(r["start_line"]), str(r["content"]))
            for r in await repo.chunks_of_path(org, ns, PATH)
        ],
        "live_text": await repo.live_text_for_path(org, ns, PATH),
        "innermost_11": await repo.innermost_chunk_at(org, ns, PATH, 11),
        "span": sorted(
            (int(r["start_line"]), str(r["content"]))
            for r in await repo.source_chunks_for_span(org, ns, PATH, 1, 12, MODEL)
        ),
        "spans": sorted(await repo.chunk_spans_for_path(org, ns, PATH)),
        "grep": _held(await repo.grep_chunks(org, ns, "needle")),
        "grep_files": (await repo.grep_files(org, ns, "return"))[0],
        "contains": [
            (int(r["start_line"]), int(r["end_line"]))
            for r in await repo.chunk_contains(org, ns, PATH, "return")
        ],
        "lexical": _held(
            await repo.lexical_search_chunks(org, ns, MODEL, ["needle", "return"], [1.0, 1.0])
        ),
        "vector": [
            (str(r["scope"]), int(r["start_line"]))
            for r in await repo.vector_search_chunks(org, ns, MODEL, VECTORS["shared"], pool=5)
        ],
        "definitions": _held(
            await repo.definition_chunks(org, ns, MODEL, [(PATH, "shared"), (PATH, "dev_only")])
        ),
        "by_keys": _held(
            await repo.chunks_by_keys(org, ns, MODEL, [(PATH, str(i)) for i in IDS.values()])
        ),
        "literals": sorted(
            (str(r["literal"]), str(r["scope"]), int(r["start_line"]), int(r["end_line"]))
            for r in await repo.literal_function_chunks(
                org, ns, MODEL, ["needle", "return"], per_literal=5
            )
        ),
        "scope_files": await repo.scope_file_count(org, ns, MODEL, SearchScope()),
        "exact_rerank": [
            (str(r["scope"]), int(r["start_line"]))
            for r in await repo.exact_rerank_by_ids(
                org,
                ns,
                MODEL,
                VECTORS["shared"],
                [(PATH, str(i)) for i in IDS.values()],
            )
        ],
    }


@pytest.mark.asyncio
async def test_each_member_reads_its_own_chunks_at_its_own_lines(org: str) -> None:
    await get_client().connect()
    repo = CodeRepo()
    main, dev = await _reads(repo, org, MAIN), await _reads(repo, org, DEV)

    assert main["live_chunks"] == sorted(LINES[MAIN])
    assert dev["live_chunks"] == sorted(LINES[DEV])
    assert main["chunks_of_path"] == [(1, SHARED), (4, MAIN_ONLY)]
    assert dev["chunks_of_path"] == [(1, DEV_ONLY), (11, SHARED)]
    assert main["live_text"].startswith(SHARED) and DEV_ONLY not in main["live_text"]
    assert dev["live_text"].startswith(DEV_ONLY)
    assert dev["live_text"].splitlines()[10] == "def shared():"
    assert main["innermost_11"] is None and dev["innermost_11"] == SHARED
    assert main["grep"] == [("main_only", 4, 5)]
    assert dev["grep"] == [("dev_only", 1, 2)]
    assert dev["grep_files"][0]["first_line"] == 1
    assert dev["contains"] == [(1, 2), (11, 12)]
    assert dev["lexical"] == [("dev_only", 1, 2), ("shared", 11, 12)]
    assert dev["vector"][0] == ("shared", 11)
    assert {s for s, _ in main["vector"]} == {"shared", "main_only"}
    assert main["definitions"] == [("shared", 1, 2)]
    assert dev["definitions"] == sorted([("dev_only", 1, 2), ("shared", 11, 12)])
    assert main["by_keys"] == sorted(LINES[MAIN])
    assert dev["by_keys"] == sorted(LINES[DEV])
    assert dev["literals"] == [
        ("needle", "dev_only", 1, 2),
        ("return", "dev_only", 1, 2),
        ("return", "shared", 11, 12),
    ]
    assert dev["scope_files"] == main["scope_files"] == 1
    assert dev["exact_rerank"][0] == ("shared", 11)
    for answers in (main, dev):
        for op, value in answers.items():
            assert value or op == "innermost_11", f"{op} answered nothing"


@pytest.mark.asyncio
async def test_a_member_answers_as_the_same_content_of_its_own_does(org: str) -> None:
    await get_client().connect()
    repo = CodeRepo()
    assert await _reads(repo, org, DEV) == await _reads(repo, org, SOLO)


@pytest.mark.asyncio
async def test_a_grep_of_a_member_returns_the_rows_of_the_same_content_of_its_own(
    org: str,
) -> None:
    """Both chunks match; the member's lines put its own chunk before the shared one where
    the store's first writer put the shared one first. The rows come back as the same
    content of its own returns them: the member's lines, kind and commit, in the member's
    line order, with no column the statement did not select."""
    await get_client().connect()
    repo = CodeRepo()
    dev = await repo.grep_chunks(org, DEV, "def ")
    solo = await repo.grep_chunks(org, SOLO, "def ")
    assert [(r["scope"], r["start_line"]) for r in dev] == [("dev_only", 1), ("shared", 11)]
    assert dev == solo
    assert {r["indexed_commit"] for r in dev} == {COMMIT[DEV]}
    assert all("chunk_id" not in r for r in dev)


@pytest.mark.asyncio
async def test_a_grep_for_line_endings_reads_the_members_commit_through_its_files(
    org: str,
) -> None:
    """A literal ending in a line feed joins the chunks to the member's file rows by commit:
    the member's chunk, at the member's lines and commit, comes back as the same content of
    its own returns it."""
    await get_client().connect()
    repo = CodeRepo()
    dev = await repo.grep_chunks(org, DEV, "return 41\n")
    solo = await repo.grep_chunks(org, SOLO, "return 41\n")
    assert [(r["scope"], r["start_line"], r["end_line"]) for r in dev] == [("shared", 11, 12)]
    assert dev == solo
    assert {r["indexed_commit"] for r in dev} == {COMMIT[DEV]}


@pytest.mark.asyncio
async def test_a_grant_to_another_orgs_principal_reads_none_of_the_store(
    org: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cross-principal case: `dev` is granted to a principal of another org. Its
    chunk reads answer INDEXING through every op, so that reader gets neither `main`'s
    content nor statistics counting it; `main` keeps reading the store."""
    from datetime import UTC, datetime

    from server.core.errors import IndexingError

    async def org_readable(org: str, ns: str) -> bool:
        return True

    async def unrestricted(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(content_store, "member_eligible", _MEMBER_ELIGIBLE)
    monkeypatch.setattr("server.auth.authz.is_org_readable_code_namespace", org_readable)
    monkeypatch.setattr("server.identity.app.namespace_classification.is_restricted", unrestricted)
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    ch_client.insert(
        "loom.namespace_grants",
        [[org, DEV, "bob@other.test", "viewer", "active", now, "admin", None, 1]],
        column_names=[
            "org",
            "namespace",
            "subject",
            "role",
            "status",
            "granted_at",
            "granted_by",
            "revoked_at",
            "version",
        ],
    )
    try:
        await get_client().connect()
        repo = CodeRepo()
        reads = [
            repo.live_chunks_for_path(org, DEV, PATH, MODEL),
            repo.chunks_of_path(org, DEV, PATH),
            repo.grep_chunks(org, DEV, "needle"),
            repo.grep_files(org, DEV, "return"),
            repo.lexical_search_chunks(org, DEV, MODEL, ["needle"], [1.0]),
            repo.vector_search_chunks(org, DEV, MODEL, VECTORS["shared"]),
            repo.code_corpus_stats(org, DEV, ["needle"]),
            repo.definition_chunks(org, DEV, MODEL, [(PATH, "shared")]),
        ]
        for read in reads:
            with pytest.raises(IndexingError):
                await read
        assert _held(await repo.grep_chunks(org, MAIN, "needle")) == [("main_only", 4, 5)]
    finally:
        ch_client.command(
            "ALTER TABLE loom.namespace_grants DROP PARTITION {o:String}",
            parameters={"o": org},
        )


@pytest.mark.asyncio
async def test_a_member_whose_rows_are_gone_reads_nothing_of_the_store(
    org: str, ch_client: Any
) -> None:
    ch_client.command(
        "ALTER TABLE loom.code_chunk_members DELETE WHERE org = {o:String} AND namespace = {n:String}"
        " SETTINGS mutations_sync = 2",
        parameters={"o": org, "n": MAIN},
    )
    await get_client().connect()
    repo = CodeRepo()
    assert await repo.live_chunks_for_path(org, MAIN, PATH, MODEL) == []
    assert await repo.grep_chunks(org, MAIN, "needle") == []
    assert await repo.vector_search_chunks(org, MAIN, MODEL, VECTORS["shared"]) == []
