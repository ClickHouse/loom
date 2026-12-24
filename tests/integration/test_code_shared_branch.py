"""A branch that shares its repository's chunk content is built in full, by the ingest, into
the repository's store, and answers as the same head built with rows of its own. Against the
live ClickHouse, a real git repository and the real ingest; skips without LOOM_CH_HOST."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.code.domain.index import repos
from tests.integration._resources import unique_org
from tests.integration.test_code_content_store_live import chunk_clone
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_MAIN = {
    "src/lib.py": b"def helper():\n    return 1\n\n\ndef other():\n    return 2\n",
    "src/a.py": b"from lib import helper\n\n\ndef run_a():\n    return helper()\n",
    "src/b.py": b"def run_b():\n    return fresh()\n",
    "src/changed.py": b"def changed():\n    return helper()\n",
}
_FEAT = {
    "src/changed.py": b"def changed():\n    return other()\n\n\ndef extra():\n    return helper()\n",
    "src/new.py": b"def fresh():\n    return 4\n",
}
STORE = "crs-0123456789abcdef01234567"


def _git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(work: Path, files: dict[str, bytes]) -> str:
    for path, body in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_bytes(body)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "change")
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _a_store_of_each_test(request: pytest.FixtureRequest) -> None:
    """The tests of this module run beside each other and count a store's rows: a store each."""
    global STORE
    STORE = "crs-" + hashlib.sha256(request.node.name.encode()).hexdigest()[:24]


@pytest.fixture
async def env(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "locks"))
    org, tag = unique_org("shared"), os.urandom(4).hex()

    def entry(name: str, branch: str) -> Any:
        return repo_config(
            org=org,
            namespace=f"code-{name}-{tag}",
            repo="example/shared",
            git_dir=str(work / ".git"),
            git_branch=branch,
            path_prefixes=("src/",),
            source="registry",
        )

    entries = {
        "main": entry("main", "main"),
        "feat": entry("feat", "feat"),
        "full": entry("feat-full", "feat"),
    }
    monkeypatch.setattr(
        "server.code.domain.index.repos.configured_repos", lambda: list(entries.values())
    )
    yield CodeRepo(), entries, work


def _share(monkeypatch: pytest.MonkeyPatch, *cfgs: Any) -> None:
    """These branches share the store, whatever a read of the registry says."""
    names = {(c.org, c.namespace) for c in cfgs}
    monkeypatch.setattr(
        repos, "content_store_of", lambda org, ns: STORE if (org, ns) in names else ""
    )


async def _build_full(
    repo: Any, cfg: Any, sha: str, embedder: Any = "served", embed_reuse_from: str = ""
) -> None:
    """A full build as `loom code backfill` runs one: every file in tree order, the edges-only
    second pass against the finished name table, then the watermark and the stamps."""
    from server.code.app.index import gitrepo
    from server.code.app.index.bootstrap import record_backfill_stamps
    from server.code.app.index.ingest_resolve import forget_index_reads
    from server.embedding.embedder import get_embedder
    from tests.integration.store_writes import ingest_file

    model = get_embedder().model_name
    paths = sorted(await gitrepo.ls_tree(cfg.git_dir, sha, cfg.path_prefixes))
    for edges_only in (False, True):
        forget_index_reads()
        for path in paths:
            await ingest_file(
                repo,
                cfg.org,
                cfg.namespace,
                path=path,
                source=await gitrepo.show_file(cfg.git_dir, sha, path),
                commit_sha=sha,
                embedding_model=model,
                embedder=get_embedder() if embedder == "served" else embedder,
                embed_reuse_from=embed_reuse_from,
                edges_only=edges_only,
            )
    await repo.set_state(cfg.org, cfg.namespace, "git_head", sha)
    await record_backfill_stamps(repo, cfg.org, cfg.namespace)


async def _held(repo: Any, ns: str, table: str = "loom.code_chunks") -> int:
    row = await repo._ch.query_one(
        f"SELECT count() AS n FROM {table} FINAL WHERE namespace = {{ns:String}} "
        "AND tombstoned_at IS NULL",
        {"ns": ns},
    )
    return int(row["n"])


async def _chunks_read(repo: Any, cfg: Any) -> list[tuple]:
    """The branch's chunks as a reader sees them, by (path, scope, hash, ordinal)."""
    rows = await repo.chunk_query_all(
        cfg.org,
        cfg.namespace,
        "SELECT path, scope, content_hash, start_line, end_line, kind, content "
        "FROM loom.code_chunks FINAL WHERE org = {org:String} AND namespace = {ns:String} "
        "AND tombstoned_at IS NULL ORDER BY path, scope, content_hash, start_line",
        {"org": cfg.org, "ns": cfg.namespace},
    )
    seen: dict[tuple, int] = {}
    out = []
    for r in rows:
        key = (r["path"], r["scope"], bytes(r["content_hash"]).decode().rstrip("\x00"))
        n = seen[key] = seen.get(key, -1) + 1
        out.append((*key, n, r["start_line"], r["end_line"], str(r["kind"]), r["content"]))
    return out


_KEYS = {
    "code_files": "path, lang, content_hash, chunk_count, symbol_count, index_error",
    "code_symbols": "tier, qualified_name, symbol_id, path, start_line, end_line, kind",
    "code_edges": "tier, edge_kind, from_symbol_id, to_symbol_id, path, line, confidence",
}


async def _rows(repo: Any, table: str, cfg: Any) -> list[tuple]:
    cols = _KEYS[table]
    rows = await repo._ch.query_all(
        f"SELECT {cols} FROM loom.{table} FINAL WHERE org = {{org:String}}"
        f" AND namespace = {{ns:String}} AND tombstoned_at IS NULL ORDER BY {cols}",
        {"org": cfg.org, "ns": cfg.namespace},
    )
    return [
        tuple(v.decode().rstrip("\x00") if isinstance(v, bytes) else v for v in r.values())
        for r in rows
    ]


async def _same_as_full(repo: Any, branch: Any, full: Any) -> None:
    for table in _KEYS:
        assert await _rows(repo, table, branch) == await _rows(repo, table, full), table
    assert await _chunks_read(repo, branch) == await _chunks_read(repo, full)


async def _store_ids(repo: Any) -> set[str]:
    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunks FINAL WHERE namespace = {s:String} "
        "AND tombstoned_at IS NULL",
        {"s": STORE},
    )
    return {str(r["chunk_id"]) for r in rows}


async def _member_ids(repo: Any, ns: str, path: str = "") -> set[str]:
    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunk_members FINAL WHERE namespace = {n:String} "
        "AND tombstoned_at IS NULL AND startsWith(path, {p:String})",
        {"n": ns, "p": path},
    )
    return {str(r["chunk_id"]) for r in rows}


async def test_a_shared_branch_is_built_in_full_into_the_store_and_answers_as_a_full_index(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, entries, work = env
    main, feat, full = entries["main"], entries["feat"], entries["full"]
    _share(monkeypatch, main, feat)
    main_sha = _commit(work, _MAIN)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _FEAT)
    await _build_full(repo, main, main_sha)
    await _build_full(repo, feat, feat_sha)
    await _build_full(repo, full, feat_sha)

    assert await _held(repo, feat.namespace) == 0, "the branch holds no chunk row of its own"
    assert await _held(repo, STORE) > 0
    assert await _held(repo, feat.namespace, "loom.code_chunk_members") > 0
    await _same_as_full(repo, feat, full)


async def test_two_shared_branches_name_one_chunk_once(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chunk id is made from the store's name, not the branch's: a file the branches share
    gives the same ids, and the store holds each chunk once."""
    repo, entries, work = env
    main, feat = entries["main"], entries["feat"]
    _share(monkeypatch, main, feat)
    main_sha = _commit(work, _MAIN)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _FEAT)
    await _build_full(repo, main, main_sha)
    in_store = await _held(repo, STORE)
    await _build_full(repo, feat, feat_sha)

    assert await _member_ids(repo, main.namespace, "src/a.py") == await _member_ids(
        repo, feat.namespace, "src/a.py"
    )
    assert await _member_ids(repo, main.namespace, "src/a.py")
    changed = len(await _member_ids(repo, feat.namespace, "src/changed.py")) + len(
        await _member_ids(repo, feat.namespace, "src/new.py")
    )
    assert await _held(repo, STORE) <= in_store + changed, "only the changed files add rows"


async def test_a_search_over_two_shared_branches_names_the_branch_of_each_hit(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two branches of one store hold `src/changed.py` with different bodies, and `src/a.py`
    as one chunk of the store. A search over both names the branch that served each hit, and
    each hit carries that branch's own text and lines: the store's one row of a chunk answers
    for each branch that names it, under that branch's name."""
    from server.code.api.models_search import CodeSearchInput
    from server.code.app.search.handler import handle_code_search
    from server.embedding.embedder import get_embedder

    repo, entries, work = env
    main, feat = entries["main"], entries["feat"]
    _share(monkeypatch, main, feat)
    main_sha = _commit(work, _MAIN)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _FEAT)
    await _build_full(repo, main, main_sha)
    await _build_full(repo, feat, feat_sha)

    found = await handle_code_search(
        CodeSearchInput(
            org=main.org,
            namespaces=[main.namespace, feat.namespace],
            query="changed helper other run_a",
            top_k=20,
            bodies="auto",
            legs="lexical",
            fresh=True,
            include_lessons=False,
            deadline_ms=0,
            rerank="none",
            embedding_model=get_embedder().model_name,
        )
    )

    hits: dict[tuple[str, str], str] = {}
    for u in found.results:
        hits[(u.namespace, u.path)] = hits.get((u.namespace, u.path), "") + u.body
    assert {ns for ns, _ in hits} == {main.namespace, feat.namespace}
    assert "helper()" in hits[(main.namespace, "src/changed.py")]
    assert "other()" in hits[(feat.namespace, "src/changed.py")]
    assert (main.namespace, "src/a.py") in hits and (feat.namespace, "src/a.py") in hits


async def test_the_withheld_count_reads_a_shared_branch_through_its_view(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What an audience withheld from a search counts a shared branch's matches as it counts
    those of a branch with rows of its own: a chunk two branches share once for each, a chunk
    of one branch for it alone, each branch up to the cap."""
    from server.embedding.embedder import get_embedder

    repo, entries, work = env
    main, feat, own = entries["main"], entries["feat"], entries["full"]
    _share(monkeypatch, main, feat)
    main_sha = _commit(work, _MAIN)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _FEAT)
    await _build_full(repo, main, main_sha)
    await _build_full(repo, feat, feat_sha)
    await _build_full(repo, own, feat_sha)
    model = get_embedder().model_name

    async def counted(token: str, cap: int = 50) -> dict[str, int]:
        return await repo.lexical_candidate_counts(
            main.org, [main.namespace, feat.namespace, own.namespace], model, [token], cap=cap
        )

    held = await counted("run_a")
    assert held[main.namespace] == held[feat.namespace] == held[own.namespace] > 0
    assert set(await counted("extra")) == {feat.namespace, own.namespace}
    assert set((await counted("run_a", cap=1)).values()) == {1}


@pytest.mark.parametrize("coded", [True, False], ids=["coded", "plain"])
async def test_a_model_routed_to_its_own_table_has_member_rows_and_store_rows(
    env, monkeypatch: pytest.MonkeyPatch, coded: bool
) -> None:
    from server.core.ch import get_client
    from server.core.vectors import code_tables
    from server.embedding.embedder import get_embedder
    from server.settings import settings

    repo, entries, work = env
    main = entries["main"]
    ch = get_client()
    table = f"loom.code_chunks_routed_shared_{int(coded)}"
    await chunk_clone(ch, table, coded=coded)
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({get_embedder().model_name: {"table": table, "dim": 0}}),
    )
    code_tables.reset()
    try:
        _share(monkeypatch, main)
        await _build_full(repo, main, _commit(work, _MAIN))

        members = await _held(repo, main.namespace, "loom.code_chunk_members")
        assert members > 0
        assert await _held(repo, main.namespace, table) == 0
        assert await _held(repo, STORE, table) >= members
    finally:
        code_tables.reset()
        await ch.execute(f"DROP TABLE IF EXISTS {table}")


async def test_a_pinned_branch_goes_on_indexing_under_its_own_name(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a pin the chunk id is made from the branch's own name: an edited file gets new
    ids once, the answers stay those of a full index of the same head, and the file's old
    chunks are retired."""
    from unittest.mock import AsyncMock

    from server.code.app.index import repo_registry as reg
    from server.code.app.index import store_pin
    from server.code.store.index import CodeRepo

    repo, entries, work = env
    main, full = entries["main"], entries["full"]
    _share(monkeypatch, main)
    await _build_full(repo, main, _commit(work, _MAIN))
    kept = await _member_ids(repo, main.namespace, "src/a.py")

    written: list[dict[str, Any]] = []

    async def insert_row(self: Any, row: dict[str, Any]) -> None:
        written.append(row)

    monkeypatch.setattr(CodeRepo, "insert_code_repo_row", insert_row)
    monkeypatch.setattr(reg, "refresh_db_repos", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        reg,
        "live_row",
        AsyncMock(
            return_value={"org": main.org, "namespace": main.namespace, "content_store": STORE}
        ),
    )
    pin_cfg = repo_config(
        org=main.org, namespace=main.namespace, repo=main.repo, content_store=STORE
    )
    assert await store_pin.pin(pin_cfg) > 0
    assert written[0]["content_store"] == ""
    _share(monkeypatch)  # the registry says: rows of its own
    edit = {"src/a.py": b"from lib import helper\n\n\ndef run_a():\n    return helper() + 1\n"}
    edit_sha = _commit(work, edit)
    await _build_full(repo, main, edit_sha)
    await _build_full(repo, full, edit_sha)

    now = {
        str(r["chunk_id"])
        for r in await repo._ch.query_all(
            "SELECT chunk_id FROM loom.code_chunks FINAL WHERE namespace = {n:String} "
            "AND path = 'src/a.py' AND tombstoned_at IS NULL",
            {"n": main.namespace},
        )
    }
    assert now and not (now & kept), "the edited file's chunks have new ids; the old are retired"
    await _same_as_full(repo, main, full)


def _failing_embedder() -> Any:
    """The served embedder with every call failing."""
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    class Failing(FakeNGramEmbedder):
        async def embed(self, text: str) -> list[float]:
            raise RuntimeError("the embedder is down")

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("the embedder is down")

    return Failing(dim=settings.embedding_dim)


async def _embedded_in_the_store(repo: Any) -> int:
    row = await repo._ch.query_one(
        "SELECT count() AS n FROM loom.code_chunks FINAL WHERE namespace = {s:String} "
        "AND embedding_dim > 0 AND tombstoned_at IS NULL",
        {"s": STORE},
    )
    return int(row["n"])


@pytest.mark.parametrize("embedder", ["none", "failing"])
async def test_a_chunk_without_a_vector_does_not_replace_an_embedded_store_row(
    env, monkeypatch: pytest.MonkeyPatch, embedder: Any
) -> None:
    """A second shared branch indexes a file the store holds embedded, and comes out without a
    vector: the store keeps the vector, the first branch still finds it, and nothing the
    freeing keeps is lost."""
    from server.code.app.index import store_sweep

    repo, entries, work = env
    main, feat = entries["main"], entries["feat"]
    _share(monkeypatch, main, feat)
    main_sha = _commit(work, _MAIN)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _FEAT)
    await _build_full(repo, main, main_sha)
    embedded = await _embedded_in_the_store(repo)
    assert embedded > 0

    await _build_full(
        repo, feat, feat_sha, embedder=None if embedder == "none" else _failing_embedder()
    )

    assert await _embedded_in_the_store(repo) >= embedded
    seen = await repo.chunk_query_all(
        main.org,
        main.namespace,
        "SELECT path FROM loom.code_chunks FINAL WHERE org = {org:String} AND namespace = {ns:String} "
        "AND embedding_dim > 0 AND tombstoned_at IS NULL AND path = 'src/a.py'",
        {"org": main.org, "ns": main.namespace},
    )
    assert seen, "the first branch still holds the vector"
    assert await store_sweep.free_store(main.org, STORE) == 0


async def test_a_shared_branch_is_the_source_of_the_vectors_of_another_index(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`embed_reuse_from` names a shared branch: its vectors are read through its member
    rows, and a branch indexed with an embedder that fails still gets them."""
    repo, entries, work = env
    main, full = entries["main"], entries["full"]
    _share(monkeypatch, main)
    main_sha = _commit(work, _MAIN)
    await _build_full(repo, main, main_sha)

    await _build_full(
        repo, full, main_sha, embedder=_failing_embedder(), embed_reuse_from=main.namespace
    )

    embedded = await repo.chunk_query_all(
        full.org,
        full.namespace,
        "SELECT path FROM loom.code_chunks FINAL WHERE org = {org:String} AND namespace = {ns:String} "
        "AND embedding_dim > 0 AND tombstoned_at IS NULL",
        {"org": full.org, "ns": full.namespace},
    )
    assert {r["path"] for r in embedded} == set(_MAIN)
