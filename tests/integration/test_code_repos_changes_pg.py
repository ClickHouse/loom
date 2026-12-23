"""The repository registry's change table under the Postgres authority, on a database of
the test's own (LOOM_PG_DSN): every head write, org deletion's registry batch and a reseal
of a token mark their org in their own transaction, a write waits at the change lock while
another holds it, so seqs commit in order, and a process's read after its first takes only
the orgs that changed, dropping a deleted org's entries and opening a resealed token."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest

from server.code.app.index import repo_registry
from server.code.domain.index import repos
from server.core import mode_steps, pg, pg_code_repos, pg_mirrors
from server.erasure.store import org_scope
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """The head with the boot step recorded as passed, as after a first boot."""
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "code_self_service_enabled", True)
        monkeypatch.setattr(pg_mirrors, "_mirrors", {pg_code_repos.TABLE: pg_code_repos.MIRROR})
        monkeypatch.setattr(mode_steps, "_passed", {pg_code_repos.STEP})
        repo_registry.reset_for_tests()
        try:
            yield target
        finally:
            repo_registry.reset_for_tests()
            await pg.close_pool()


async def _changes(dsn: str) -> dict[str, int]:
    conn = await asyncpg.connect(dsn)
    try:
        rows = await conn.fetch("SELECT org, change_seq FROM loom.code_repos_changes")
    finally:
        await conn.close()
    return {r["org"]: r["change_seq"] for r in rows}


def _entry(org: str, namespace: str, **fields: Any) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "repo": f"acme/{namespace}",
        "classification": "standard",
        **fields,
    }


async def test_every_write_marks_its_org(dsn: str) -> None:
    org = unique_org("repos-changes")
    await pg_code_repos.put(_entry(org, "code-a"))
    first = (await _changes(dsn))[org]
    assert await pg_code_repos.change_access(
        org, "code-a", classification="standard", join_policy="open", created_by="ann"
    )
    second = (await _changes(dsn))[org]
    assert await pg_code_repos.deactivate(org, "code-a")
    third = (await _changes(dsn))[org]
    assert first < second < third
    assert await pg_code_repos.change_cursor() == third
    assert await pg_code_repos.changes_after(first) == [(org, third)]
    # A write that changes nothing marks nothing.
    assert not await pg_code_repos.deactivate(org, "code-a")
    assert (await _changes(dsn))[org] == third


async def test_a_write_waits_at_the_change_lock_so_seqs_commit_in_order(dsn: str) -> None:
    held, other = unique_org("repos-held"), unique_org("repos-other")
    conn = await asyncpg.connect(dsn)
    try:
        tx = conn.transaction()
        await tx.start()
        await pg_code_repos.mark(conn, held)
        write = asyncio.create_task(pg_code_repos.put(_entry(other, "code-b")))
        done, _ = await asyncio.wait({write}, timeout=0.5)
        assert not done, "a write took a change seq while another held the lock"
        assert other not in await _changes(dsn)
        await tx.commit()
        await asyncio.wait_for(write, timeout=10)
    finally:
        await conn.close()
    seqs = await _changes(dsn)
    assert seqs[held] < seqs[other]


async def test_a_read_after_the_first_takes_only_the_orgs_that_changed(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    changed, kept = unique_org("repos-changed"), unique_org("repos-kept")
    await pg_code_repos.put(_entry(changed, "code-a"))
    await pg_code_repos.put(_entry(kept, "code-b"))
    assert await repo_registry.read_registry()
    before = next(c for c in repos.registry_repos() if c.org == kept)
    read: list[Any] = []
    rows = pg_code_repos.registry_rows

    async def spy(orgs: Any = None) -> list[dict[str, Any]]:
        read.append(orgs)
        return await rows(orgs)

    monkeypatch.setattr(pg_code_repos, "registry_rows", spy)
    assert await repo_registry.read_registry()
    assert read == []  # nothing changed: one change-table read
    await pg_code_repos.put(_entry(changed, "code-c"))
    assert await repo_registry.read_registry()
    assert read == [[changed]]
    mine = [c.namespace for c in repos.registry_repos() if c.org == changed]
    assert mine == ["code-a", "code-c"]
    assert next(c for c in repos.registry_repos() if c.org == kept) is before


async def test_org_deletion_marks_the_org_and_a_read_drops_its_entries(dsn: str) -> None:
    gone, kept = unique_org("repos-gone"), unique_org("repos-stays")
    await pg_code_repos.put(_entry(gone, "code-a"))
    await pg_code_repos.put(_entry(kept, "code-b"))
    assert await repo_registry.read_registry()
    before = (await _changes(dsn))[gone]
    registry = next(b for b in org_scope.PG_ORG_BATCHES if b.table == pg_code_repos.TABLE)
    async with pg.transaction() as conn:
        n, _, _ = await org_scope.delete_pg_batch(conn, gone, registry, None, 100)
    assert n == 1
    assert (await _changes(dsn))[gone] > before
    assert await repo_registry.read_registry()
    assert {c.org for c in repos.registry_repos()} == {kept}


async def test_a_reseal_marks_the_org_and_a_read_then_opens_its_token(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process on the new root alone opens no token sealed under the old one, and after
    `loom secrets reseal` its next read takes each org it sealed again and opens its token:
    an org with a change row and one with none yet, as a copied org has. Fails when the
    reseal leaves such an org unmarked (the process keeps no token until a restart), gives
    two orgs one seq, or marks an org whose token it did not rewrite."""
    from server.cli import secrets
    from server.core.sealed_columns import STORED_PG

    old, new = "the-sealing-root-before-the-rotation", "the-sealing-root-after-the-rotation"
    resealed, kept = unique_org("repos-resealed"), unique_org("repos-opens")
    unmarked = unique_org("repos-unmarked")
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    monkeypatch.setattr(settings, "sealing_secret", old)
    token = repo_registry.encrypt_token("ghp_before")
    await pg_code_repos.put(_entry(resealed, "code-a", github_token_enc=token))
    await pg_code_repos.put(_entry(unmarked, "code-c", github_token_enc=token))
    monkeypatch.setattr(settings, "sealing_secret", new)
    token = repo_registry.encrypt_token("ghp_after")
    await pg_code_repos.put(_entry(kept, "code-b", github_token_enc=token))
    assert await repo_registry.read_registry()
    assert {c.org: c.github_token for c in repos.registry_repos()} == {
        resealed: "",
        unmarked: "",
        kept: "ghp_after",
    }
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("DELETE FROM loom.code_repos_changes WHERE org = $1", unmarked)
    finally:
        await conn.close()
    before = await _changes(dsn)

    monkeypatch.setattr(settings, "sealing_secret_previous", old)  # the reseal's own environment
    e = next(c for c in STORED_PG if c.table == pg_code_repos.TABLE)
    registry = (e.table, e.key, e.column, e.path, e.purpose, e.where)
    assert await secrets._reseal_pg_table(*registry, dry_run=True) == (2, [])
    assert await _changes(dsn) == before
    assert await secrets._reseal_pg_table(*registry, dry_run=False) == (2, [])
    monkeypatch.setattr(settings, "sealing_secret_previous", "")

    after = await _changes(dsn)
    assert min(after[resealed], after[unmarked]) > max(before.values())
    assert after[resealed] != after[unmarked] and after[kept] == before[kept]
    assert await repo_registry.read_registry()
    assert {c.org: c.github_token for c in repos.registry_repos()} == {
        resealed: "ghp_before",
        unmarked: "ghp_before",
        kept: "ghp_after",
    }
