"""A file whose compiler-tier document a delta skipped reads as stale, although the
tier's watermark moved past the file's last change, until a later delta applies it. The
marks stay out of the whole-namespace state reads."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.code.app.index import scip_delta
from server.code.app.index.scip_delta import (
    ScipDelta,
    ScipEdge,
    ScipFile,
    ScipSymbol,
    apply_delta,
)
from server.code.app.symbol.coverage import _ctor_edge_coverage
from server.code.store.index import CodeRepo
from server.core.ch import get_client
from tests.integration._resources import unique_org


@pytest.mark.asyncio
async def test_a_skipped_document_is_stale_until_a_delta_applies_it(ch_client: Any) -> None:
    org, ns = unique_org("scip-stale-mark"), "code-stale-mark"
    paths = ["src/a.cpp", "src/bad.cpp"]
    changed = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(hours=1)
    ch_client.insert(
        "loom.code_files",
        [[org, ns, p, changed] for p in paths],
        column_names=["org", "namespace", "path", "created_at"],
    )
    await get_client().connect()
    repo = CodeRepo()
    await repo.set_state(org, ns, "scip_commit", "a" * 40)  # the tier ran after the change
    assert await repo.scip_stale_paths(org, ns, paths) == set()

    skip = ScipDelta(commit="b" * 40, skipped_files=["src/bad.cpp"])
    await apply_delta(repo, org, ns, skip, tier="clang")
    await repo.set_state(org, ns, "scip_commit", "b" * 40)
    assert await repo.scip_stale_paths(org, ns, paths) == {"src/bad.cpp"}
    assert await repo.scip_stale_marks(org, ns, "clang") == {"src/bad.cpp"}
    assert await repo.scip_stale_marks(org, ns, "python") == set()
    assert not any(k.startswith("scip_stale:") for k in await repo.all_state(org, ns))
    many = await repo.all_state_many([(org, ns)])
    assert not any(k.startswith("scip_stale:") for k in many[(org, ns)])

    await apply_delta(
        repo,
        org,
        ns,
        ScipDelta(commit="c" * 40, files=[ScipFile(path="src/bad.cpp")]),
        tier="clang",
    )
    assert await repo.scip_stale_paths(org, ns, paths) == set()
    assert await repo.scip_stale_marks(org, ns, "clang") == set()


@pytest.mark.asyncio
async def test_a_refresh_by_the_previous_build_retires_the_mark(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rollout order: this build marks a skipped file, then the previous build, which
    writes no marks, applies a clean delta for the file and moves the watermark. Its
    apply is this build's without `_mark_stale` (a version-1 delta lists no skipped
    files). The file reads fresh and constructor coverage complete; a mark written after
    that refresh counts again."""
    org, ns = unique_org("scip-stale-rollout"), "code-stale-rollout"
    path = "src/bad.cpp"
    changed = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(hours=1)
    ch_client.insert(
        "loom.code_files",
        [[org, ns, path, changed]],
        column_names=["org", "namespace", "path", "created_at"],
    )
    await get_client().connect()
    repo = CodeRepo()
    await repo.set_state(org, ns, "scip_ctor_calls", "1")

    async def read() -> tuple[set[str], set[str], bool]:
        coverage, _ = await _ctor_edge_coverage(repo, org, ns)
        return (
            await repo.scip_stale_paths(org, ns, [path]),
            await repo.scip_stale_marks(org, ns, "clang"),
            coverage,
        )

    await apply_delta(repo, org, ns, ScipDelta(commit="b" * 40, skipped_files=[path]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "b" * 40)
    assert await read() == ({path}, {path}, False)

    async def no_marks(*a: Any) -> None:
        return None

    clean = ScipFile(path=path, symbols=[ScipSymbol(qualified_name="make", line_start=3)])
    with monkeypatch.context() as previous_build:
        previous_build.setattr(scip_delta, "_mark_stale", no_marks)
        await apply_delta(repo, org, ns, ScipDelta(commit="c" * 40, files=[clean]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "c" * 40)
    assert await read() == (set(), set(), True)

    await apply_delta(repo, org, ns, ScipDelta(commit="d" * 40, skipped_files=[path]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "d" * 40)
    assert await read() == ({path}, {path}, False)


@pytest.mark.asyncio
async def test_a_failed_apply_keeps_the_mark(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry of a skipped file inserts its symbols, then the round's edge insert
    fails: the watermark stays where the skip left it. The mark still counts, so the
    file reads stale and constructor coverage incomplete. The previous build's retry
    that lands both inserts retires the mark once the tier's watermark moves."""
    org, ns = unique_org("scip-stale-partial"), "code-stale-partial"
    path = "src/bad.cpp"
    changed = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(hours=1)
    ch_client.insert(
        "loom.code_files",
        [[org, ns, path, changed]],
        column_names=["org", "namespace", "path", "created_at"],
    )
    await get_client().connect()
    repo = CodeRepo()
    await repo.set_state(org, ns, "scip_ctor_calls", "1")

    async def read() -> tuple[set[str], set[str], bool]:
        coverage, _ = await _ctor_edge_coverage(repo, org, ns)
        return (
            await repo.scip_stale_paths(org, ns, [path]),
            await repo.scip_stale_marks(org, ns, "clang"),
            coverage,
        )

    await apply_delta(repo, org, ns, ScipDelta(commit="b" * 40, skipped_files=[path]), tier="clang")
    await repo.set_state(org, ns, "scip_commit", "b" * 40)
    assert await read() == ({path}, {path}, False)

    retry = ScipDelta(
        commit="c" * 40,
        files=[
            ScipFile(
                path=path,
                symbols=[ScipSymbol(qualified_name="make", line_start=3, line_end=5)],
                edges=[ScipEdge(from_qualified_name="make", to_qualified_name="Widget", line=4)],
            )
        ],
    )
    insert_rows = repo.insert_rows

    async def edges_fail(table: str, rows: list[dict[str, Any]]) -> None:
        if table == "code_edges":
            raise ConnectionError("edge insert failed")
        await insert_rows(table, rows)

    with monkeypatch.context() as failing:
        failing.setattr(repo, "insert_rows", edges_fail)
        with pytest.raises(ConnectionError):
            await apply_delta(repo, org, ns, retry, tier="clang")
    # the round's symbol insert landed before the edge insert failed
    assert (await repo.live_symbols_for_paths(org, ns, [path], "scip")).get(path)
    assert await read() == ({path}, {path}, False)

    async def no_marks(*a: Any) -> None:
        return None

    with monkeypatch.context() as previous_build:
        previous_build.setattr(scip_delta, "_mark_stale", no_marks)
        await apply_delta(repo, org, ns, retry, tier="clang")
    assert await read() == ({path}, {path}, False)  # rows whole, watermark not yet moved
    await repo.set_state(org, ns, "scip_commit", "c" * 40)
    assert await read() == (set(), set(), True)
