"""What a repository is served to under an audience: its stored grants, its trunk's when a
branch takes the trunk's readers, narrowed by this process's operator entry where it sets
the key, never `public` on a restricted repository, and refused when the rows are unread."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app import repo_audience
from server.code.domain.audience import Stored
from server.code.domain.index import repos
from server.code.domain.index.repos import EntryIndex
from server.code.store.index import code_repo_audience as store
from server.core.errors import BackendUnavailableError
from tests.unit.code_fixtures import repo_config

ORG = "acme"
STORED_ROWS = repo_audience.stored_rows  # before the unit fixture replaces it


class _Directory:
    def __init__(self, trunks: dict[str, str], restricted: set[str]) -> None:
        self.trunks = trunks
        self.restricted = restricted

    async def trunk_of(self, org: str, namespace: str) -> str | None:
        return self.trunks.get(namespace)

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return namespace in self.restricted


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Four repositories: `app` (its branch `app-rc` takes its readers), `tools`, whose
    operator entry allows only `group:ops`, `vault`, restricted, and `bare`, never set."""
    entries = {
        "app": repo_config(org=ORG, namespace="app"),
        "app-rc": repo_config(org=ORG, namespace="app-rc"),
        "tools": repo_config(org=ORG, namespace="tools", audience_grants=("group:ops",)),
        "vault": repo_config(org=ORG, namespace="vault"),
        "bare": repo_config(org=ORG, namespace="bare"),
    }
    rows = {
        "app": Stored(("group:eng", "public"), "op", 0, ""),
        "app-rc": Stored(("group:eng",), "op", 0, ""),
        "tools": Stored(("group:eng", "group:ops"), "op", 0, ""),
        "vault": Stored(("group:eng", "public"), "op", 0, ""),
    }
    index = EntryIndex(
        entries={(ORG, ns): (c, None) for ns, c in entries.items()},
        branches={},
        kept_own={},
        trunks=frozenset(),
    )
    monkeypatch.setattr(repos, "entry_index", lambda: index)
    monkeypatch.setattr(
        repo_audience, "directory", lambda: _Directory({"app-rc": "app"}, {"vault"})
    )

    async def stored_rows(org: str) -> dict[str, Stored]:
        return rows if org == ORG else {}

    monkeypatch.setattr(repo_audience, "stored_rows", stored_rows)
    return rows


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "served"),
    [
        ("app", (("group:eng", "public"), "op")),
        # a branch that takes its trunk's readers reads the trunk's grants, not its own row
        ("app-rc", (("group:eng", "public"), "op")),
        # the operator entry narrows the stored list at once
        ("tools", (("group:ops",), "op")),
        ("vault", (("group:eng",), "op")),
        ("bare", ((), "")),
    ],
)
async def test_a_repository_is_served_its_grants(
    world: dict[str, Any], namespace: str, served: tuple[tuple[str, ...], str]
) -> None:
    assert await repo_audience.served_grants(ORG, namespace) == served


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("grant", "namespaces"),
    [
        # `app-rc` reads its trunk's grants: the caller adds a trunk's branches
        ("group:eng", {"app", "vault"}),
        ("group:ops", {"tools"}),
        ("public", {"app"}),
        ("group:other", set()),
    ],
)
@pytest.mark.usefixtures("public_grants_on")
async def test_a_grant_names_the_repositories_that_serve_it(
    world: dict[str, Any], grant: str, namespaces: set[str]
) -> None:
    assert await repo_audience.granted_namespaces(ORG, [grant]) == namespaces


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_grants_on")
async def test_several_grants_name_the_repositories_that_serve_any_of_them(
    world: dict[str, Any],
) -> None:
    assert await repo_audience.granted_namespaces(ORG, ["group:ops", "public"]) == {
        "tools",
        "app",
    }


@pytest.mark.asyncio
async def test_unread_rows_refuse_rather_than_serve_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repo_audience, "stored_rows", STORED_ROWS)

    async def unread(org: str) -> dict[str, Stored]:
        raise RuntimeError("ClickHouse client not connected")

    monkeypatch.setattr(store, "load_org", unread)
    with pytest.raises(BackendUnavailableError):
        await repo_audience.stored_rows(ORG)


@pytest.mark.asyncio
async def test_a_dry_run_counts_every_span_a_bounded_number_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a trunk with many inheriting branches sends its four counting statements
    per span all at once, or when a span's counts are lost from the sums."""
    import asyncio

    from server.code.store.index import CodeRepo
    from server.knowledge.app import document_reads
    from server.memory.app import query, records

    running = peak = 0

    async def table_counts(self: Any, org: str, span: str) -> dict[str, int]:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return {"code_chunks": 10, "code_files": 2}

    async def one(org: str, span: str) -> int:
        return 1

    async def two(org: str, span: str) -> int:
        return 2

    monkeypatch.setattr(CodeRepo, "table_counts", table_counts)
    monkeypatch.setattr(query, "shared_memory_count", one)
    monkeypatch.setattr(records, "shared_record_count", two)
    monkeypatch.setattr(document_reads, "shared_document_count", one)
    branches = [f"app-{i}" for i in range(6)]
    counted = await repo_audience.counts(ORG, "app", branches)
    assert counted.namespaces == ["app", *branches]
    assert (counted.chunks, counted.files, counted.rows) == (70, 14, 28)
    assert peak == repo_audience._SPANS_AT_ONCE


@pytest.mark.asyncio
async def test_a_dry_run_counts_only_the_records_written_for_no_one_user() -> None:
    """Fails when the count takes a record written for one user, which adding `public`
    serves to no other audience, as a shared one."""
    from server.memory.store.record_query import shared_record_count

    sent: list[tuple[str, dict[str, Any]]] = []

    class _Recorder:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, int]:
            sent.append((sql, params))
            return {"n": 3}

    assert await shared_record_count(ORG, "app", ch=_Recorder()) == 3  # type: ignore[arg-type]
    ((sql, params),) = sent
    assert "user_id = '-'" in sql and "status = 'active'" in sql
    assert params == {"org": ORG, "ns": "app"}
