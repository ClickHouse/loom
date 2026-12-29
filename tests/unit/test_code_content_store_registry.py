"""The registry names the store a branch reads its chunk content from: the column
`content_store` of `loom.code_repos`, empty for a branch with rows of its own."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.code.app.index import repo_registry
from server.core import pg_code_repos
from tests.unit.code_fixtures import repo_config

ROOT = Path(__file__).resolve().parents[2]


def _row(**over: object) -> dict[str, object]:
    return {"org": "o", "namespace": "n", "repo": "acme/r", "active": True, **over}


def test_a_row_names_its_store_and_an_entry_without_one_reads_its_own_rows() -> None:
    assert repo_registry.row_to_config(_row(content_store="crs-0123")).content_store == "crs-0123"
    assert repo_registry.row_to_config(_row()).content_store == ""
    assert repo_registry.row_to_config(_row(content_store=None)).content_store == ""


def test_a_removed_row_names_no_store_on_either_authority() -> None:
    clickhouse = (ROOT / "server/code/store/index/code_repos.py").read_text()
    assert "if(active, content_store, '') AS content_store" in clickhouse
    assert "CASE WHEN active THEN content_store ELSE '' END AS content_store" in (
        pg_code_repos._REGISTRY
    )


def test_the_members_table_is_keyed_like_the_chunk_table_it_names_rows_of() -> None:
    sql = (ROOT / "schemas" / "schema.sql").read_text()
    keys = []
    for table in ("code_chunks", "code_chunk_members"):
        body = sql.split(f"CREATE TABLE IF NOT EXISTS loom.{table}\n", 1)[1]
        keys.append(next(ln for ln in body.splitlines() if ln.startswith("ORDER BY")))
    assert keys[0] == keys[1] == "ORDER BY (org, namespace, embedding_model, path, chunk_id)"


async def test_a_grant_for_a_services_end_user_is_refused_on_a_shared_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The registry is read for the one grant that could reach beyond the org rule, so a branch
    added a moment ago on another server counts."""
    from unittest.mock import AsyncMock

    from server.code.store.index import CodeRepo
    from server.core.errors import ValidationError
    from server.identity.app import grants

    shared = AsyncMock(return_value="crs-x")
    monkeypatch.setattr(CodeRepo, "content_store_of", shared)
    with pytest.raises(ValidationError, match="pin it first"):
        await grants._refuse_outside_org_rule("o", "n", "user:abc123")
    await grants._refuse_outside_org_rule("o", "n", "alice")  # the org rule admits an org principal
    assert shared.await_count == 1, "only a grant that could reach beyond the org rule reads it"
    monkeypatch.setattr(CodeRepo, "content_store_of", AsyncMock(return_value=""))
    await grants._refuse_outside_org_rule("o", "other", "user:abc123")  # rows of its own


def test_the_id_the_copy_makes_is_the_id_the_extractor_makes_repeated_chunks_included() -> None:
    """The copy has the hash of a chunk's text and no text: its id function lives outside the
    extractor (whose code stamps every index) and gives `Chunk.chunk_id`'s ids."""
    from server.code.domain.extract.chunker import Chunk
    from server.code.domain.index import content_stores

    for ordinal in (0, 1, 2):
        chunk = Chunk(
            "src/a.py", "mod.f", "function", 1, 3, "def f():\n    pass\n", ordinal=ordinal
        )
        for namespace in ("code-main", content_stores.store_namespace("o", "acme/r")):
            assert content_stores.chunk_id_in(
                namespace, chunk.path, chunk.scope, chunk.content_hash, ordinal
            ) == chunk.chunk_id(namespace)


def test_the_copy_reads_the_head_a_row_was_embedded_with() -> None:
    """The signature (here over three lines) and the structural description the copy hashes
    are the ones the row's text was built with; an LLM's description is no structural one."""
    from server.code.domain.extract.context_text import build_context_text
    from server.code.domain.index import content_stores

    signature = "(first,\n    second,\n    third=2)"
    text = build_context_text(
        path="a.sql",
        scope="mod.f",
        signature=signature,
        description="-- Tags: alpha",
        content="SELECT 1",
        calls=["g"],
    )
    row = {"context_text": text, "scope": "mod.f", "context_description": "-- Tags: alpha"}
    assert content_stores.row_head({**row, "context_source": "structural"}) == (
        signature,
        "-- Tags: alpha",
    )
    assert content_stores.row_head({**row, "context_source": "llm"}) == (signature, "")
    assert content_stores.row_head({**row, "context_text": ""}) == ("", "")


async def test_an_older_read_never_replaces_what_a_strict_read_put_in_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read that holds the row of before a pin, and applies after the strict refresh that
    read the pinned row, would route the next write to the store again: reads apply one at a
    time, in the order they started."""
    import asyncio

    from server.code.domain.index import repos
    from server.code.store.index import CodeRepo
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repo_registry.pg, "enabled", lambda: False)
    repo_registry.reset_for_tests()
    before = [_row(content_store="crs-0123")]
    after = [_row(content_store="", pinned=True)]
    reading, release, calls = asyncio.Event(), asyncio.Event(), []

    async def registry_rows(self: CodeRepo) -> list[dict[str, object]]:
        calls.append(1)
        if len(calls) == 1:  # the older read holds the row it read, applies when released
            reading.set()
            rows = before
            await release.wait()
            return rows
        return after

    monkeypatch.setattr(CodeRepo, "registry_rows", registry_rows)
    older = asyncio.create_task(repo_registry.read_registry())
    await reading.wait()
    strict = asyncio.create_task(repo_registry.read_registry(strict=True))
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.gather(older, strict)

    assert repos.content_store_of("o", "n") == "", "the pinned row stays"
    repo_registry.reset_for_tests()


@pytest.mark.parametrize("change", ["removed", "pinned"])
async def test_a_strict_registry_read_is_sequential(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """A replica that lags answers with the shared row of before the change unless the read asks
    for sequential consistency: the claim of a writer and the pass's second read both do."""
    from types import SimpleNamespace

    from server.code.app.index import grants, ingest_pass
    from server.code.domain.index import repos
    from server.code.store.index import CodeRepo
    from server.core.ch import sequential_reads_active
    from server.core.errors import ValidationError
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repo_registry.pg, "enabled", lambda: False)
    before = _row(content_store="crs-0123", row_kind="page")
    after = _row(content_store="", row_kind="page", active=change == "pinned", pinned=True)

    async def registry_rows(self: CodeRepo) -> list[dict[str, object]]:
        return [after if sequential_reads_active() else before]

    monkeypatch.setattr(CodeRepo, "registry_rows", registry_rows)
    repo_registry.reset_for_tests()
    try:
        await repo_registry.read_registry()
        assert repos.content_store_of("o", "n") == "crs-0123", "the replica lags"
        (cfg,) = repos.registry_repos()
        if change == "pinned":
            assert await grants.route_read("o", "n") == ""
        else:
            with pytest.raises(ValidationError, match="was removed"):
                await grants.route_read("o", "n")
        await repo_registry.read_registry()
        assert await ingest_pass._registry_read_again([cfg], SimpleNamespace(errors=[]))
        assert repos.content_store_of("o", "n") == ""
        assert repos.still_listed("o", "n") is (change == "pinned")
    finally:
        repo_registry.reset_for_tests()


@pytest.mark.parametrize("column", ["repo", "git_remote", "git_branch"])
async def test_a_pin_and_a_copy_of_an_entry_that_was_replaced_are_refused(
    monkeypatch: pytest.MonkeyPatch, column: str
) -> None:
    """A pin and the copy into the store find another repository, remote or branch under the
    namespace once they hold their claim: neither is done to it, and the same entry's is."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from server.code.app.index import store_fill, store_pin
    from server.code.domain.index import repos
    from server.core.errors import ValidationError

    row = _row(git_remote="https://github.com/acme/r.git", git_branch="main", row_kind="page")
    cfg = repo_registry.row_to_config(row)
    held = dict(row)
    monkeypatch.setattr(repo_registry, "live_row", AsyncMock(return_value=held))
    monkeypatch.setattr(repo_registry, "refresh_db_repos", AsyncMock(return_value=[]))
    monkeypatch.setattr(repos, "shares_store", lambda _org, _repo: True)
    monkeypatch.setattr(store_fill.erasing, "being_erased", AsyncMock(return_value=False))
    monkeypatch.setattr(store_pin, "_require_built", AsyncMock())
    repo = SimpleNamespace(_ch=None, get_state=AsyncMock(return_value="0"))

    assert await store_pin._live_store(cfg, None) == ""
    assert (await store_fill._conditions(cfg, repo)).claimable
    held[column] = "other"
    with pytest.raises(ValidationError, match="added again") as refused:
        await store_pin._live_store(cfg, None)
    assert refused.value.to_detail()["code"] == "BUSY"
    assert not (await store_fill._conditions(cfg, repo)).claimable


def test_an_entry_added_again_with_an_empty_field_is_another_one() -> None:
    """An empty remote or branch reads as the row's entry does: the remote its repository's name
    gives, and `master`. An operator entry's access row names no repository of its own."""
    row = _row(git_remote="https://git.example.net/acme/r.git", git_branch="main", row_kind="page")
    cfg = repo_registry.row_to_config(row)
    assert not repo_registry.names_another(cfg, row)
    for column in ("git_remote", "git_branch"):
        assert repo_registry.names_another(cfg, {**row, column: ""}), column
    plain = {**row, "git_remote": "", "git_branch": ""}
    assert not repo_registry.names_another(repo_registry.row_to_config(plain), plain)
    assert not repo_registry.names_another(cfg, {**row, "repo": "other/r", "row_kind": "access"})
    on_disk = repo_config(repo="handbook", git_remote="", git_branch="main")  # a clone's name
    listed = {"repo": "handbook", "git_remote": "", "git_branch": "main"}
    assert not repo_registry.names_another(on_disk, listed)
    assert repo_registry.names_another(on_disk, {**listed, "git_remote": "https://x.example/h.git"})
