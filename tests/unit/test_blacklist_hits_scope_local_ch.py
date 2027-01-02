"""A blacklist pattern's `hit_count` and `last_hit_at`, on `clickhouse local` against the
production tables: the refusals are counted by the guard's own writes, and `blacklist.list`
serves a pattern's figures only from the refusals of writes into the namespaces of the org
its caller reads (`resolve_org_scope`). An org pattern refuses writes in every namespace of
the org and a global one in every org, so a count over the others would tell a viewer when
a write it cannot read was refused."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

import server.auth.context as ctx
from server.core import pg
from server.core.naming import shadow_of
from server.memory.api.models_blacklist import BlacklistListInput
from server.memory.app import blacklist, blacklist_guard
from server.memory.store import blacklist as blacklist_repo
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG, OTHER_ORG = "acme", "beta"
ORG_PATTERN = "5b1c0000-0000-4000-8000-000000000001"
GLOBAL_PATTERN = "5b1c0000-0000-4000-8000-000000000002"
TEAM_A_PATTERN = "5b1c0000-0000-4000-8000-000000000003"
_PATTERNS = (
    (ORG_PATTERN, ORG, "*", "secret", "org"),
    (GLOBAL_PATTERN, "*", "*", "forbidden", "global"),
    (TEAM_A_PATTERN, ORG, "team-a", "private", "namespace"),
)
T1, T2, T3 = (datetime(2026, 12, 1, 9, minute) for minute in (0, 10, 20))


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[clickhouse_local.KeptCH]:
    """The blacklist and its hit counts on clickhouse-local, the three patterns stored and
    loaded in the guard's cache, with no hit counted yet."""
    ch = clickhouse_local.KeptCH(
        tmp_path, clickhouse_local.ddl("blacklist"), clickhouse_local.ddl("blacklist_hits")
    )
    ch.create(
        "INSERT INTO loom.blacklist (pattern_id, org, namespace, pattern, scope, created_at) "
        "VALUES "
        + ", ".join(
            f"('{pid}', '{org}', '{ns}', '{text}', '{scope}', '2026-11-01 00:00:00')"
            for pid, org, ns, text, scope in _PATTERNS
        )
    )
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(blacklist_guard, "get_client", lambda: ch)
    monkeypatch.setattr(blacklist_repo, "_default_client", lambda: ch)
    monkeypatch.setattr(blacklist_guard, "_ensure_loaded", AsyncMock())
    monkeypatch.setattr(
        blacklist_guard,
        "_cache",
        blacklist_guard._by_org(
            blacklist_guard.BlacklistPattern(pid, org, ns, text, "substring", scope, "r")
            for pid, org, ns, text, scope in _PATTERNS
        ),
    )
    monkeypatch.setattr(blacklist_guard, "_pending_hits", {})
    blacklist_guard._hits_written.clear()
    yield ch
    blacklist_guard._hits_written.clear()


async def _refused(
    monkeypatch: pytest.MonkeyPatch, org: str, namespace: str, value: str, at: datetime
) -> None:
    """A write of `value` into (`org`, `namespace`) that a pattern refuses at `at`, its hit
    written before this returns."""
    monkeypatch.setattr(blacklist_guard, "naive_utc_now_seconds", lambda: at)
    with pytest.raises(HTTPException) as refusal:
        await blacklist_guard.enforce_on_insert(org=org, namespace=namespace, value=value)
    assert refusal.value.status_code == 422
    await blacklist_guard.flush_hits()


def _reads(monkeypatch: pytest.MonkeyPatch, *namespaces: str) -> None:
    """The caller reads `namespaces` of its org, as a member's scope lists them."""

    async def scope(org: str, **_: Any) -> ctx.OrgScopeFilter:
        return ctx.OrgScopeFilter(
            accessible=True,
            where=" AND namespace IN {ns_list:Array(String)}",
            params={"ns_list": list(namespaces)},
            names=tuple(namespaces),
        )

    monkeypatch.setattr(ctx, "resolve_org_scope", scope)


def _reads_org_whole(monkeypatch: pytest.MonkeyPatch, *hidden: str) -> None:
    """The caller reads every namespace of its org but `hidden`, as an org admin's scope
    leaves out a restricted namespace it holds no grant for, and every reserved name."""

    async def scope(org: str, **_: Any) -> ctx.OrgScopeFilter:
        return await ctx._org_wide(org, "", {}, "namespace", hidden, labelled=False)

    monkeypatch.setattr(ctx, "resolve_org_scope", scope)


async def _figures(namespace: str) -> dict[str, tuple[int, datetime | None]]:
    out = await blacklist.handle_blacklist_list(BlacklistListInput(org=ORG, namespace=namespace))
    return {
        row.pattern_id: (
            row.hit_count,
            row.last_hit_at.replace(tzinfo=None) if row.last_hit_at else None,
        )
        for row in out.rows
    }


async def test_an_org_pattern_counts_only_the_refusals_in_namespaces_the_caller_reads(
    local: clickhouse_local.KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a viewer of team-a sees an org pattern's count or time move as writes into
    team-b, or into a restricted namespace, are refused: each reader is served the
    refusals in its own namespaces, and an org admin those of every namespace its scope
    admits."""
    await _refused(monkeypatch, ORG, "team-a", "a secret", T1)
    await _refused(monkeypatch, ORG, "team-b", "a secret", T2)
    await _refused(monkeypatch, ORG, "team-b", "another secret", T2)
    await _refused(monkeypatch, ORG, "restricted", "the secret", T3)

    _reads(monkeypatch, "team-a")
    assert (await _figures("team-a"))[ORG_PATTERN] == (1, T1)
    _reads(monkeypatch, "team-b")
    assert (await _figures("team-b"))[ORG_PATTERN] == (2, T2)
    _reads(monkeypatch, "team-a", "team-b")
    assert (await _figures("team-a"))[ORG_PATTERN] == (3, T2)
    _reads_org_whole(monkeypatch, "restricted")
    assert (await _figures("team-a"))[ORG_PATTERN] == (3, T2)
    _reads_org_whole(monkeypatch)
    assert (await _figures("team-a"))[ORG_PATTERN] == (4, T3)


async def test_a_global_pattern_counts_no_refusal_of_another_org(
    local: clickhouse_local.KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reader of one org sees a global pattern's count or time move as another
    org's write is refused. The cell administrator, who reads the deployment whole, is
    served every org's refusals."""
    await _refused(monkeypatch, OTHER_ORG, "team-x", "forbidden words", T1)
    await _refused(monkeypatch, ORG, "team-a", "forbidden words", T2)

    _reads_org_whole(monkeypatch)
    assert (await _figures("team-a"))[GLOBAL_PATTERN] == (1, T2)
    _reads(monkeypatch, "team-b")
    assert (await _figures("team-b"))[GLOBAL_PATTERN] == (0, None)
    (row,) = (await blacklist.list_global(10)).rows
    assert row.pattern_id == GLOBAL_PATTERN
    assert row.last_hit_at is not None
    assert (row.hit_count, row.last_hit_at.replace(tzinfo=None)) == (2, T2)


async def test_a_refusal_of_a_derived_shadow_s_write_is_counted_for_no_namespace_reader(
    local: clickhouse_local.KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a viewer of team-a sees its namespace pattern's count move as a write into
    team-a's derived shadow is refused: the shadow holds rows drawn from reads of other
    namespaces too, served only to a reader of all of them, so its refusals are filed under
    the shadow's name, which no namespace scope admits."""
    await _refused(monkeypatch, ORG, "team-a", "private note", T1)
    await _refused(monkeypatch, ORG, shadow_of("team-a"), "private note", T2)

    _reads(monkeypatch, "team-a")
    assert (await _figures("team-a"))[TEAM_A_PATTERN] == (1, T1)
    _reads_org_whole(monkeypatch)
    assert (await _figures("team-a"))[TEAM_A_PATTERN] == (1, T1)


async def test_a_caller_who_reads_no_namespace_of_the_org_is_served_no_refusal(
    local: clickhouse_local.KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an inaccessible scope, one whose namespaces could not be told, reads the
    counts unfiltered instead of serving none."""
    await _refused(monkeypatch, ORG, "team-a", "a secret", T1)

    async def nothing(org: str, **_: Any) -> ctx.OrgScopeFilter:
        return ctx.OrgScopeFilter(accessible=False, where="", params={})

    monkeypatch.setattr(ctx, "resolve_org_scope", nothing)
    figures = await _figures("team-a")
    assert figures[ORG_PATTERN] == (0, None)
    assert set(figures) == {ORG_PATTERN, GLOBAL_PATTERN, TEAM_A_PATTERN}
