"""A new branch's first index takes its vectors from the indexed sibling nearest to it, not
from the entry it was added from, and its rows are those of the same branch indexed with no
reuse. Against the live ClickHouse, a real git repository and the real ingest; skips without
LOOM_CH_HOST."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_MAIN = {f"src/{n}.py": f"def {n}_fn():\n    return '{n} v1'\n".encode() for n in "abcde"}
_NEAR = {"src/a.py": b"def a_fn():\n    return 'a v2'\n"}
_FEAT = {
    "src/a.py": b"def a_fn():\n    return 'a v2'\n",
    "src/b.py": b"def b_fn():\n    return 'b v2'\n",
    "src/c.py": b"def c_fn():\n    return 'c v2'\n",
}
_TABLES = {
    "code_files": "path, lang, content_hash, blob_sha, chunk_count, symbol_count",
    "code_chunks": "path, content",
    "code_symbols": "tier, qualified_name, symbol_id, path, start_line, end_line",
    "code_edges": "tier, edge_kind, from_symbol_id, to_symbol_id, path, line",
}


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
    org, tag = unique_org("reuse"), os.urandom(4).hex()

    def entry(name: str, branch: str, **kw: Any) -> Any:
        return repo_config(
            org=org,
            namespace=f"code-{name}-{tag}",
            repo="example/reuse",
            git_dir=str(work / ".git"),
            git_branch=branch,
            path_prefixes=("src/",),
            source="registry",
            **kw,
        )

    main = entry("main", "main")
    entries = {
        "main": main,
        "near": entry("near", "near"),
        "feat": entry("feat", "feat", embed_reuse_from=main.namespace),
        "plain": entry("plain", "feat"),
    }
    monkeypatch.setattr(
        "server.code.domain.index.repos.configured_repos", lambda: list(entries.values())
    )
    return CodeRepo(), entries, work


async def _build_full(repo: Any, cfg: Any, sha: str) -> None:
    """A full build of `sha`, the watermark last."""
    from server.code.app.index import gitrepo
    from server.code.app.index.bootstrap import record_backfill_stamps
    from server.code.app.index.ingest import ingest_file
    from server.embedding.embedder import get_embedder

    for path in sorted(await gitrepo.ls_tree(cfg.git_dir, sha, cfg.path_prefixes)):
        await ingest_file(
            repo,
            cfg.org,
            cfg.namespace,
            path=path,
            source=await gitrepo.show_file(cfg.git_dir, sha, path),
            commit_sha=sha,
            embedding_model=get_embedder().model_name,
            embedder=get_embedder(),
        )
    await repo.set_state(cfg.org, cfg.namespace, "git_head", sha)
    await record_backfill_stamps(repo, cfg.org, cfg.namespace)


async def _first_index(repo: Any, cfg: Any, sha: str) -> None:
    from server.code.app.index.bootstrap import index_slice
    from server.code.app.index.pass_budget import git_text_source

    with git_text_source(cfg.git_dir, sha):
        progress = await index_slice(cfg, repo, sha)
    assert progress["stage"] in ("ready", "embedding")


async def _rows(table: str, cfg: Any) -> list[tuple]:
    from server.core.ch import get_client

    cols = _TABLES[table]
    rows = await get_client().query_all(
        f"SELECT {cols} FROM loom.{table} FINAL WHERE org = {{org:String}}"
        " AND namespace = {ns:String} AND tombstoned_at IS NULL ORDER BY " + cols,
        {"org": cfg.org, "ns": cfg.namespace},
    )
    return [tuple(str(v) for v in r.values()) for r in rows]


async def test_a_first_index_takes_its_vectors_from_the_nearest_sibling(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import bootstrap, embed_reuse
    from server.embedding.embedder import get_embedder

    repo, entries, work = env
    main_sha = _commit(work, _MAIN)
    _git(work, "checkout", "-q", "-b", "near")
    near_sha = _commit(work, _NEAR)
    _git(work, "checkout", "-q", "-b", "feat", main_sha)
    feat_sha = _commit(work, _FEAT)
    await _build_full(repo, entries["main"], main_sha)
    await _build_full(repo, entries["near"], near_sha)

    # the fake provider stores stubs in a first index; embed with it here, so that reuse shows
    monkeypatch.setattr(bootstrap, "bootstrap_embedder", lambda: get_embedder())
    real, taken = embed_reuse.reusable_vectors, []

    async def spy(repo_: Any, org: str, source: str, **kw: Any) -> Any:
        found = await real(repo_, org, source, **kw)
        taken.append((source, kw["path"], len(found)))
        return found

    monkeypatch.setattr(embed_reuse, "reusable_vectors", spy)
    await _first_index(repo, entries["feat"], feat_sha)
    assert {s for s, _p, _n in taken} == {entries["near"].namespace}
    assert [n for _s, p, n in taken if p == "src/a.py"][0] > 0

    # the same head with no reuse: the same rows
    async def no_source(*_a: Any, **_k: Any) -> str:
        return ""

    monkeypatch.setattr(bootstrap, "reuse_source", no_source)
    taken.clear()
    await _first_index(repo, entries["plain"], feat_sha)
    assert not any(n for _s, _p, n in taken)
    for table in _TABLES:
        assert await _rows(table, entries["feat"]) == await _rows(table, entries["plain"]), table
