"""A document version retired before a deployment-wide embedding rebuild stays retired
after it, as real SQL on clickhouse-local.

A retirement is a row of `loom.chunk_supersessions` under the embedding model label of
the chunk rows it retires, and every reader matches it by the label of the chunk rows it
reads. A rebuild publishes every chunk row, a retired version's too, under one new label,
so its publication first writes each retirement again under that label
(`chunks.carry_retirements`). Migration 520 writes the retirements of a label that no
chunk row carries under each label the chunk rows carry.

A defect these fail on: a carried row that takes a later time than the version's first
retirement, a carry that changes a row of another label or folds two orgs' or two
namespaces' versions into one, a second send that a `FINAL` read shows, a migration that
writes a row where every retirement stands under a label the chunk rows carry, and a
replaced or deleted version that a search, a count or a read at a past time serves under
the new label.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from server.knowledge.app.search import HybridSearchQuery, hybrid_search
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import past_time as past_time_repo
from tests.unit.clickhouse_local import CLICKHOUSE, COPIED_CHUNKS, KeptCH, ddl, migration

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MIGRATION = "520_chunk_retirements_under_chunk_labels.sql"
OLD, OTHER, NEW = "embed-a", "embed-b", "embed-c"
REPLACED, DELETED, MOVED = "doc://replaced", "doc://deleted", "doc://moved"
# A document's first version, the version that replaced it, and another document's only one.
FIRST_VERSION, SECOND_VERSION, ONLY_VERSION = 10, 20, 30
REPLACED_AT, DELETED_AT, LATER = (
    datetime(2026, 3, 1, 9),
    datetime(2026, 3, 2, 9),
    datetime(2026, 3, 3, 9),
)

# A retirement row: (org, namespace, embedding model, address, version, retired at).
Retirement = tuple[str, str, str, str, int, datetime]


def _retirements(rows: list[Retirement]) -> str:
    values = ", ".join(
        f"('{org}', '{namespace}', '{model}', '{uri}', {version}, '{at:%Y-%m-%d %H:%M:%S}')"
        for org, namespace, model, uri, version, at in rows
    )
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) VALUES {values}"
    )


def _chunks(*rows: tuple[str, int, str]) -> str:
    """One chunk of org `o`, namespace `docs`, for each (address, version, model)."""
    values = ", ".join(
        f"('o', 'docs', '{uri}', 0, 'deploy window', 'runbook', {version}, '{model}', "
        "3072, arrayWithConstant(3072, toBFloat16(0.1)))"
        for uri, version, model in rows
    )
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        f"doc_version, embedding_model, embedding_dim, embedding) VALUES {values}"
    )


async def _stored(ch: KeptCH, *, merged: bool = True) -> list[Retirement]:
    """The retirement rows in key order: one a key (`FINAL`), or each row as stored."""
    rows = await ch.query_all(
        "SELECT org, namespace, embedding_model, source_uri, doc_version, superseded_at "
        f"FROM loom.chunk_supersessions{' FINAL' if merged else ''} "
        "ORDER BY org, namespace, embedding_model, source_uri, doc_version, superseded_at"
    )
    return [
        (
            str(r["org"]),
            str(r["namespace"]),
            str(r["embedding_model"]),
            str(r["source_uri"]),
            int(r["doc_version"]),
            r["superseded_at"],
        )
        for r in rows
    ]


async def test_the_carry_writes_each_retired_version_under_the_label_at_its_first_time(
    tmp_path: Path,
) -> None:
    """Two versions retired under one label and a third under another, one of them under
    both at two times, the same address and version in another org and in another
    namespace, a version retired under the target label alone, one the target label
    holds at a later time than the label that retired it first, and one it holds at an
    earlier time than another label. Fails when a version has
    no row under the target label or two, when its row takes another time than the
    earliest any label holds, when a row of another label changes or the target's row of
    a version no other label holds, and when a second send changes what a `FINAL` read
    returns."""
    ch = KeptCH(tmp_path, ddl("chunk_supersessions"))
    before: list[Retirement] = [
        ("o", "docs", OLD, REPLACED, FIRST_VERSION, REPLACED_AT),
        ("o", "docs", OLD, DELETED, ONLY_VERSION, DELETED_AT),
        ("o", "docs", OTHER, MOVED, ONLY_VERSION, LATER),
        ("o", "docs", OTHER, REPLACED, FIRST_VERSION, LATER),
        ("p", "docs", OLD, REPLACED, FIRST_VERSION, DELETED_AT),
        ("o", "notes", OLD, REPLACED, FIRST_VERSION, LATER),
        ("o", "docs", NEW, "doc://since", ONLY_VERSION, LATER),
        # A version the target label retired first: its row keeps its time.
        ("o", "docs", OTHER, "doc://first", ONLY_VERSION, LATER),
        ("o", "docs", NEW, "doc://first", ONLY_VERSION, DELETED_AT),
    ]
    # The target label's own row of a version another label retired earlier: the carried
    # row replaces it.
    held_later: Retirement = ("o", "docs", NEW, DELETED, ONLY_VERSION, LATER)
    await ch.execute(_retirements([*before, held_later]))

    await chunks_repo.carry_retirements(NEW, ch=ch)

    carried: list[Retirement] = [
        ("o", "docs", NEW, REPLACED, FIRST_VERSION, REPLACED_AT),
        ("o", "docs", NEW, DELETED, ONLY_VERSION, DELETED_AT),
        ("o", "docs", NEW, MOVED, ONLY_VERSION, LATER),
        ("p", "docs", NEW, REPLACED, FIRST_VERSION, DELETED_AT),
        ("o", "notes", NEW, REPLACED, FIRST_VERSION, LATER),
    ]
    assert await _stored(ch) == sorted(before + carried)

    await chunks_repo.carry_retirements(NEW, ch=ch)
    assert await _stored(ch) == sorted(before + carried)


async def test_the_migration_writes_a_label_no_chunk_carries_under_each_label_chunks_carry(
    tmp_path: Path,
) -> None:
    """The chunk rows carry two labels and the retirements stand under a third and under
    one of the two. Fails when a retirement of the label no chunk row carries is missing
    under a label the chunk rows carry or takes another time, when a retirement under a
    label the chunk rows carry is written under the other, when a stored row changes,
    and when a rerun changes what a `FINAL` read returns."""
    ch = KeptCH(
        tmp_path, "SET enable_quantized_codec = 1", ddl("chunks"), ddl("chunk_supersessions")
    )
    await ch.execute(
        _chunks(
            (REPLACED, FIRST_VERSION, NEW),
            (REPLACED, SECOND_VERSION, NEW),
            (DELETED, ONLY_VERSION, NEW),
            (MOVED, ONLY_VERSION, OTHER),
        )
    )
    before: list[Retirement] = [
        ("o", "docs", OLD, REPLACED, FIRST_VERSION, REPLACED_AT),
        ("o", "docs", OLD, DELETED, ONLY_VERSION, DELETED_AT),
        ("o", "docs", OTHER, MOVED, ONLY_VERSION, LATER),
    ]
    await ch.execute(_retirements(before))

    for statement in migration(MIGRATION):
        await ch.execute(statement)

    written: list[Retirement] = [
        ("o", "docs", label, uri, version, at)
        for label in (OTHER, NEW)
        for uri, version, at in (
            (REPLACED, FIRST_VERSION, REPLACED_AT),
            (DELETED, ONLY_VERSION, DELETED_AT),
        )
    ]
    assert await _stored(ch) == sorted(before + written)

    for statement in migration(MIGRATION):
        await ch.execute(statement)
    assert await _stored(ch) == sorted(before + written)


@pytest.mark.parametrize("labels", [(OLD,), (OLD, OTHER), ()], ids=["one", "two", "no chunk"])
async def test_the_migration_writes_nothing_where_the_chunks_carry_every_retirement_s_label(
    tmp_path: Path, labels: tuple[str, ...]
) -> None:
    """Every retirement stands under a label the chunk rows carry, or the table holds no
    chunk row. Fails when the migration stores a row: a retirement written under a label
    its version has no chunk row of, or under no label at all."""
    ch = KeptCH(
        tmp_path, "SET enable_quantized_codec = 1", ddl("chunks"), ddl("chunk_supersessions")
    )
    if labels:
        await ch.execute(
            _chunks(*((f"doc://{n}", ONLY_VERSION, label) for n, label in enumerate(labels)))
        )
    before: list[Retirement] = [
        ("o", "docs", label, REPLACED, FIRST_VERSION, REPLACED_AT) for label in labels or (OLD,)
    ]
    await ch.execute(_retirements(before))

    for statement in migration(MIGRATION):
        await ch.execute(statement)

    assert await _stored(ch, merged=False) == sorted(before)


async def test_a_version_retired_under_the_old_label_reads_retired_under_the_new_one(
    tmp_path: Path,
) -> None:
    """The rows a rebuild publishes: every chunk row under the new label, a replaced
    version's and a deleted document's too, and their retirements under the old one, where
    a reader of the new label's chunk rows reads the two versions as live. Fails when a
    search, a count, the live versions or a read at a past time serves the replaced
    version or the deleted document under the new label once the retirements are carried,
    when the version that replaced it is not served, and when a read at a time before the
    replacement does not serve the replaced version."""
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        ddl("chunk_ivf"),
    )
    await ch.execute(
        _chunks(
            (REPLACED, FIRST_VERSION, NEW),
            (REPLACED, SECOND_VERSION, NEW),
            (DELETED, ONLY_VERSION, NEW),
        )
    )
    await ch.execute(COPIED_CHUNKS)
    await ch.execute(
        _retirements(
            [
                ("o", "docs", OLD, REPLACED, FIRST_VERSION, REPLACED_AT),
                ("o", "docs", OLD, DELETED, ONLY_VERSION, DELETED_AT),
            ]
        )
    )
    query = HybridSearchQuery(
        org="o", namespaces=("docs",), embedding_model=NEW, query_vec=[0.1] * 3072, top_k=20
    )

    async def found() -> set[tuple[str, int]]:
        return {(h.source_uri, h.doc_version) for h in await hybrid_search(query, ch=ch)}

    async def live() -> dict[str, set[int]]:
        return await chunks_repo.live_versions_by_uri(
            "o", "docs", [REPLACED, DELETED], embedding_model=NEW, ch=ch
        )

    # A retirement under another label than the chunk rows' retires none of them.
    everything = {(REPLACED, FIRST_VERSION), (REPLACED, SECOND_VERSION), (DELETED, ONLY_VERSION)}
    assert await found() == everything
    assert await live() == {REPLACED: {FIRST_VERSION, SECOND_VERSION}, DELETED: {ONLY_VERSION}}

    await chunks_repo.carry_retirements(NEW, ch=ch)

    assert await found() == {(REPLACED, SECOND_VERSION)}
    assert await live() == {REPLACED: {SECOND_VERSION}}
    assert await chunks_repo.count_active_for_doc("o", "docs", REPLACED, ch=ch) == 1
    assert await chunks_repo.count_active_for_doc("o", "docs", DELETED, ch=ch) == 0

    # The carried rows keep each retirement's time, so a read at a past time serves what
    # was live then: the first version before its replacement, the second after it.
    async def at(k: int, k_s: datetime) -> list[int]:
        passages = await past_time_repo.passages_at("o", "docs", NEW, REPLACED, k, k_s, ch=ch)
        return [int(p["doc_version"]) for p in passages]

    assert await at(FIRST_VERSION, REPLACED_AT - timedelta(hours=1)) == [FIRST_VERSION]
    assert await at(SECOND_VERSION, REPLACED_AT + timedelta(hours=1)) == [SECOND_VERSION]
