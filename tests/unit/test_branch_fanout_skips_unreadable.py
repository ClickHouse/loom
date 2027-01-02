"""A fan-out Loom expanded skips the branches the caller cannot
read and names those `code.repos` lists to it; a list the caller named
still fails closed.

A release branch in the registry that the caller has not joined must not turn
every `code.backport_gap {code-clickhouse, pr_number}` answer into
AUTH_INSUFFICIENT by authorizing every configured branch at once."""

from __future__ import annotations

import pytest

from server.code.app import backport as code_backport
from server.code.app import search_fanout as fanout


def _patch_readable(monkeypatch: pytest.MonkeyPatch, readable: set[str]) -> None:
    async def row_reach(org: str, ns: str, role: object) -> bool:
        return ns in readable

    import server.auth.authz as authz

    monkeypatch.setattr(authz, "row_reach", row_reach)


@pytest.mark.asyncio
async def test_readable_subset_splits_and_discloses(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_readable(monkeypatch, {"code-clickhouse-26-8"})
    readable, skipped = await fanout.readable_subset(
        "clickhouse", ["code-clickhouse-26-8", "code-clickhouse-26-9"]
    )
    assert readable == ["code-clickhouse-26-8"]
    assert skipped == [{"namespace": "code-clickhouse-26-9", "reason": "not_readable"}]


def _configured(monkeypatch: pytest.MonkeyPatch, listed: set[str]) -> None:
    """A trunk and its release branches 26.6 to 26.9; of those the caller cannot read,
    `code.repos` lists `listed` to it."""
    from types import SimpleNamespace

    import server.code.app.repos as code_repos
    import server.code.domain.index.repos as repos

    cfgs = [
        SimpleNamespace(org="clickhouse", namespace=ns, git_branch=b, repo="ClickHouse/ClickHouse")
        for ns, b in [
            ("code-clickhouse", "master"),
            *((f"code-clickhouse-26-{i}", f"26.{i}") for i in range(6, 10)),
        ]
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: cfgs)

    async def shown(auth: object, org: str, namespaces: list[str]) -> frozenset[str]:
        return frozenset(ns for ns in namespaces if ns in listed)

    monkeypatch.setattr(code_repos, "listed", shown)


@pytest.mark.asyncio
async def test_an_implicit_expansion_skips_the_unreadable_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """26.9 is listed to the caller request-only and named; 26.6 is hidden from it and
    neither named nor counted."""
    _patch_readable(monkeypatch, {"code-clickhouse-26-8", "code-clickhouse-26-7"})
    _configured(monkeypatch, {"code-clickhouse-26-9"})
    kept, skipped = await code_backport.branches_in_reach(
        "clickhouse", "code-clickhouse", [], op="code.backport_gap"
    )
    assert [b for b, _ in kept] == ["code-clickhouse-26-8", "code-clickhouse-26-7"]
    assert skipped == [{"namespace": "code-clickhouse-26-9", "reason": "not_readable"}]


@pytest.mark.asyncio
async def test_named_branches_fail_closed_before_any_stage_reads_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stages that authorize a branch later run only on some paths (a fix with
    symbols, files, or `exact`); the fix stage reads every named branch's ledger first."""
    from server.core.errors import AuthInsufficientError

    _patch_readable(monkeypatch, {"code-clickhouse-26-8"})
    _configured(monkeypatch, set())
    with pytest.raises(AuthInsufficientError):
        await code_backport.branches_in_reach(
            "clickhouse", "code-clickhouse", ["26.8", "26.9"], op="code.backport_gap"
        )
    kept, skipped = await code_backport.branches_in_reach(
        "clickhouse", "code-clickhouse", ["26.8"], op="code.backport_gap"
    )
    assert kept == [("code-clickhouse-26-8", "26.8")] and skipped == []


def test_both_outputs_carry_the_disclosure() -> None:
    from server.code.api.models_history import CodeBackportGapOutput, CodeBackportGapsOutput

    assert "skipped_branches" in CodeBackportGapOutput.model_fields
    assert "skipped_branches" in CodeBackportGapsOutput.model_fields


@pytest.mark.asyncio
async def test_init_registers_the_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from server.cli import code_maintenance
    from server.code.app.index import registry

    seen: list[str] = []

    async def ensure(cfg: object, **_: object) -> bool:
        seen.append(cfg.namespace)
        return True

    monkeypatch.setattr(registry, "ensure_registered", ensure)
    await code_maintenance._register_after_init(
        SimpleNamespace(org="clickhouse", namespace="code-clickhouse-26-9")
    )
    assert seen == ["code-clickhouse-26-9"]

    async def boom(cfg: object, **_: object) -> bool:
        raise RuntimeError("clickhouse down")

    monkeypatch.setattr(registry, "ensure_registered", boom)
    await code_maintenance._register_after_init(
        SimpleNamespace(org="clickhouse", namespace="x")
    )  # fail-quiet
