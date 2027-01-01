"""A file the index retires, or records over `code_ingest_max_file_bytes`, keeps no live
row of its earlier content on a live ClickHouse: a delete takes its test facet rows with
its chunks and symbols, and a file grown past the cap keeps only the file row that
records why it has no chunk. The retirement scan retires the rows a build that did not
retire them left: the facet rows of a deleted file, and those a file past the cap kept
behind its error row. Another file's rows stay as they were."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from server.code.app.index.ingest import ingest_file, tombstone_file
from server.code.app.index.ingest_stats import SKIPPED
from server.code.domain.extract.context_text import module_of
from server.code.domain.git_blob import blob_sha
from server.code.store.index import CodeRepo, build_row
from server.core.ch import get_client
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

FIRST, SECOND = "a" * 40, "b" * 40
PATH, OTHER = "app/settings.py", "app/other.py"
SOURCE = b'import os\n\nTOKEN = os.environ["API_TOKEN"]\n\n\ndef token():\n    return TOKEN\n'
OTHER_SOURCE = b'import os\n\nHOME = os.environ["HOME"]\n'
GROWN = SOURCE + b"# padding\n" * 20


def _text(value: Any) -> str:
    return value.decode().rstrip("\x00") if isinstance(value, bytes) else str(value)


async def _live(repo: CodeRepo, org: str, ns: str, path: str) -> dict[str, int]:
    return {
        "code_chunks": len(await repo.live_chunks_for_path(org, ns, path, "m")),
        "code_symbols": len(await repo.live_symbols_for_path(org, ns, path, "treesitter")),
        "code_test_facets": len(await repo.live_facets_for_path(org, ns, path)),
        "code_files": len(await repo.live_files_for_path(org, ns, path)),
    }


async def _indexed(org: str, ns: str) -> CodeRepo:
    await get_client().connect()
    repo = CodeRepo()
    for path, source in ((PATH, SOURCE), (OTHER, OTHER_SOURCE)):
        stats = await ingest_file(
            repo, org, ns, path=path, source=source, commit_sha=FIRST, embedding_model="m"
        )
        assert not stats.error and not stats.skipped
    held = await _live(repo, org, ns, PATH)
    assert held == {"code_chunks": 1, "code_symbols": 2, "code_test_facets": 1, "code_files": 1}
    (facet,) = await repo.live_facets_for_path(org, ns, PATH)
    assert (facet["facet_kind"], facet["name"]) == ("env_var", "API_TOKEN")
    return repo


async def _other_unchanged(repo: CodeRepo, org: str, ns: str) -> None:
    (facet,) = await repo.live_facets_for_path(org, ns, OTHER)
    assert (facet["facet_kind"], facet["name"], facet["path"]) == ("env_var", "HOME", OTHER)
    assert (await _live(repo, org, ns, OTHER))["code_files"] == 1


async def test_a_deleted_file_keeps_no_test_facet_row(ch_client: Any) -> None:
    org, ns = unique_org("retired-file"), "code-retired"
    repo = await _indexed(org, ns)

    await tombstone_file(repo, org, ns, path=PATH, embedding_model="m")
    assert await _live(repo, org, ns, PATH) == dict.fromkeys(
        ("code_chunks", "code_symbols", "code_test_facets", "code_files"), 0
    )
    await _other_unchanged(repo, org, ns)


async def test_a_file_grown_past_the_size_cap_keeps_only_its_error_row(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("grown-file"), "code-retired"
    repo = await _indexed(org, ns)

    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", len(SOURCE))
    stats = await ingest_file(
        repo, org, ns, path=PATH, source=GROWN, commit_sha=SECOND, embedding_model="m"
    )
    error = f"{SKIPPED}: {len(GROWN)} bytes > code_ingest_max_file_bytes ({len(SOURCE)})"
    assert stats.error == error
    assert await _live(repo, org, ns, PATH) == {
        "code_chunks": 0,
        "code_symbols": 0,
        "code_test_facets": 0,
        "code_files": 1,
    }
    (file,) = await repo.live_files_for_path(org, ns, PATH)
    assert file["created_at"] is not None and int(file["version"]) > 0
    fixed = ("indexed_commit", "blob_sha", "content_hash", "declaration_digest")
    stored = {k: _text(v) if k in fixed else v for k, v in file.items()}
    assert {k: v for k, v in stored.items() if k not in ("created_at", "version")} == {
        "org": org,
        "namespace": ns,
        "path": PATH,
        "lang": "python",
        "module": module_of(PATH),
        "content_hash": hashlib.sha256(GROWN).hexdigest(),
        "size_bytes": len(GROWN),
        "loc": GROWN.count(b"\n") + 1,
        "chunk_count": 0,
        "symbol_count": 0,
        "index_error": error,
        "indexed_commit": SECOND,
        "blob_sha": blob_sha(GROWN),
        "declaration_digest": "",
        "tombstoned_at": None,
    }
    await _other_unchanged(repo, org, ns)


async def test_the_retirement_scan_retires_rows_an_earlier_build_left(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.domain.index.repos import RepoConfig
    from server.embedding import embedder

    org, ns = unique_org("orphan-rows"), "code-retired"
    repo = await _indexed(org, ns)
    other = await _live(repo, org, ns, OTHER)
    # A file deleted while a build that kept its facet rows served: they outlive its file row
    gone = "app/gone.py"
    stale = {"org": org, "namespace": ns, "path": gone, "line": 3, "indexed_commit": FIRST}
    await repo.insert_rows(
        "code_test_facets",
        [build_row("code_test_facets", facet_kind="env_var", name="ALPHA_MODE", **stale)],
    )
    await repo.insert_rows(
        "code_contract_facets",
        [build_row("code_contract_facets", facet_kind="http_call", name="GET /v1/a", **stale)],
    )
    # PATH grew past the cap under a build that kept its earlier rows behind the error row
    error = f"{SKIPPED}: {len(GROWN)} bytes > code_ingest_max_file_bytes ({len(SOURCE)})"
    row = build_row(
        "code_files",
        org=org,
        namespace=ns,
        path=PATH,
        lang="python",
        module=module_of(PATH),
        content_hash=hashlib.sha256(GROWN).hexdigest(),
        size_bytes=len(GROWN),
        loc=GROWN.count(b"\n") + 1,
        index_error=error,
        indexed_commit=SECOND,
        blob_sha=blob_sha(GROWN),
    )
    await repo.insert_rows("code_files", [row])
    (before,) = await repo.live_files_for_path(org, ns, PATH)
    assert before["index_error"] == error and before["chunk_count"] == 0

    async def in_scope(cfg: Any, head: str) -> Any:
        return lambda path: True

    # Every row is past the grace, which a file being ingested would otherwise keep
    monkeypatch.setattr(settings, "code_ingest_max_pass_seconds", 0)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", False)
    monkeypatch.setattr(ingest_pass, "scope_at", in_scope)
    monkeypatch.setattr(embedder, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    cfg = RepoConfig(
        org=org,
        namespace=ns,
        repo="acme/app",
        git_dir="",
        git_remote="",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
    )
    result = CodeIngestResult()
    await ingest_pass._retire_refused(repo, cfg, SECOND, result)
    assert result.errors == [] and not result.partial

    assert await repo.live_facets_for_path(org, ns, gone) == []
    assert await repo.live_contracts_for_path(org, ns, gone) == []
    assert await _live(repo, org, ns, PATH) == {
        "code_chunks": 0,
        "code_symbols": 0,
        "code_test_facets": 0,
        "code_files": 1,
    }
    assert await repo.live_edges_for_path(org, ns, PATH, "treesitter") == []
    assert await repo.live_files_for_path(org, ns, PATH) == [before]  # every field as it was
    await _other_unchanged(repo, org, ns)
    assert await _live(repo, org, ns, OTHER) == other
    assert await repo.get_state(org, ns, ingest_pass._RETIRE_DONE_KEY)
