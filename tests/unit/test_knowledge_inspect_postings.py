"""The postings section of `knowledge.inspect`: the state of a namespace's postings
with its counts, and the finding on a large namespace whose postings are not complete.

The handler cases stub the store read; the statement runs on clickhouse-local over the
production tables, beside the worker that writes the `terms` row it reads.

A defect these fail on: a block that reports another state than the `terms` row, a count
that includes a retired version, a chunk with no vector or a row stored twice, a count
that reads another org or namespace, a reset reported as pending after the worker deleted
for it, a report of a whole org that is not ordered by size, a finding on a small or a
complete namespace, none on a large one that is not complete, and a failed read that
answers zeros.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app import inspect as ki
from server.knowledge.domain import chunk_terms as terms
from server.knowledge.store import chunk_terms as store
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import ddl
from tests.unit.test_chunk_terms_view import _chunk
from tests.unit.test_chunk_terms_worker import (
    _a_process_a_statement,  # noqa: F401 — the fixture
    _db,
    _Kept,
    _step,
)
from tests.unit.test_knowledge_inspect import MODEL, POSTINGS, T1, Stubs, _inp, stubs  # noqa: F401

needs_clickhouse = pytest.mark.skipif(
    not clickhouse_local.CLICKHOUSE, reason="clickhouse binary not installed"
)
RESET_AT = datetime(2026, 1, 3)


def _row(**over: Any) -> list[dict[str, Any]]:
    return [{**POSTINGS[0], **over}]


@pytest.mark.asyncio
async def test_inspect_reports_the_postings_state_and_counts(stubs: Stubs) -> None:  # noqa: F811
    """Fails when the block carries another value than the store read, when the read
    is made for another namespace or model, when a namespace that holds nothing reads
    as anything but `none` with zero counts, or when a report of one document reads the
    namespace's postings."""
    stubs.answers["postings"] = _row(
        state="filling",
        chunk_rows=492_000,
        rankable_chunks=1_200_000,
        filled_by_last_check=7,
        orphans_found_by_last_check=2,
        reset_requested_at=RESET_AT,
    )
    out = await ki.handle_knowledge_inspect(_inp())
    assert out.postings is not None
    assert out.postings.model_dump() == {
        "state": "filling",
        "chunk_rows": 492_000,
        "rankable_chunks": 1_200_000,
        "checked_at": T1.replace(tzinfo=UTC),
        "filled_by_last_check": 7,
        "orphans_found_by_last_check": 2,
        "reset_requested_at": RESET_AT.replace(tzinfo=UTC),
    }
    assert stubs.calls["postings"] == [("o", "ns", {"model": MODEL})]
    assert not [line for line in out.skipped if line.startswith("postings")]

    # A namespace with no documents: no row, so `none` and zero counts, and no finding.
    stubs.answers["postings"] = []
    empty = await ki.handle_knowledge_inspect(_inp())
    assert empty.postings is not None
    assert empty.postings.model_dump() == {
        "state": "none",
        "chunk_rows": 0,
        "rankable_chunks": 0,
        "checked_at": None,
        "filled_by_last_check": 0,
        "orphans_found_by_last_check": 0,
        "reset_requested_at": None,
    }
    assert ki.TEXT_RANKING not in {f.code for f in empty.findings}
    assert ki.TEXT_RANKING in empty.coverage.rules_run and empty.coverage.complete

    # A report of one document leaves the namespace's postings unread.
    stubs.calls.clear()
    one = await ki.handle_knowledge_inspect(_inp(source_uri="docs/b.md"))
    assert one.postings is None and "postings" not in stubs.calls
    assert "postings: not read for one document" in one.skipped


@pytest.mark.asyncio
async def test_a_large_namespace_that_ranks_from_text_gets_the_finding_and_a_small_one_does_not(
    stubs: Stubs,  # noqa: F811
) -> None:
    """Fails when the finding is reported at or below 100,000 rankable chunks, for a
    complete namespace of any size, or not at all above it; when it is a warning; when
    its count is not the rankable chunks; and when its text names an exact name its
    `refs` carry."""
    large = ki.TEXT_RANKING_CHUNKS + 1
    assert ki.TEXT_RANKING_CHUNKS == 100_000

    async def findings(**over: Any) -> list[Any]:
        stubs.answers["postings"] = _row(**over)
        out = await ki.handle_knowledge_inspect(_inp(sample_limit=5))
        # It follows the chunk checks, each of which is listed whether it hit or not.
        assert [f.code for f in out.findings][: len(ki._CHECKS)] == list(ki._CHECKS)
        assert ki.TEXT_RANKING in out.coverage.rules_run and out.coverage.complete
        return [f for f in out.findings if f.code == ki.TEXT_RANKING]

    for state in ("none", "filling"):
        [hit] = await findings(state=state, rankable_chunks=large, chunk_rows=40_000)
        assert (hit.kind, hit.severity, hit.source_op) == (
            "system_state",
            "info",
            "knowledge.inspect",
        )
        assert (hit.count, hit.population, hit.share) == (large, large, 1.0)
        assert (hit.samples, hit.samples_complete, hit.sample_limit) == ([], False, 5)
        assert (hit.rule_version, hit.ingested, hit.ingested_samples) == (1, 0, [])
        assert "ranks from chunk text in every state" in hit.detail
        text = hit.detail + hit.remedy + hit.exceptions + hit.uncertainty
        assert not [r for r in hit.refs if not r.isalpha() and r in text]
        assert "loom lexical-postings-reset --org <org> --namespace <namespace>" in hit.refs
    # At the threshold, and below it, whatever the state.
    assert await findings(state="filling", rankable_chunks=ki.TEXT_RANKING_CHUNKS) == []
    assert await findings(state="none", rankable_chunks=12, chunk_rows=0) == []
    # A complete namespace of any size.
    assert await findings(state="complete", rankable_chunks=large, chunk_rows=large) == []


@pytest.mark.asyncio
async def test_a_failed_postings_read_leaves_the_block_null_and_the_check_skipped(
    stubs: Stubs,  # noqa: F811
) -> None:
    """Fails when a read that failed answers a block of zeros, which reads as a
    namespace with no postings, or leaves the report complete."""
    stubs.answers["postings"] = RuntimeError("boom")
    out = await ki.handle_knowledge_inspect(_inp())
    assert out.postings is None and "postings: RuntimeError" in out.skipped
    assert out.coverage.rules_skipped == [ki.TEXT_RANKING] and not out.coverage.complete
    # The chunk checks ran: their read is another one.
    assert [f.code for f in out.findings] == list(ki._CHECKS)


def _terms_row(namespace: str, version: int, idx: int, *, org: str = "o") -> str:
    """A chunk row of a posting that names no chunk of the fixture."""
    return (
        "INSERT INTO loom.chunk_terms (org, namespace, term, version_id, chunk_idx) "
        f"VALUES ('{org}', '{namespace}', '', {version}, {idx})"
    )


async def _postings(ch: _Kept, namespace: str | None = "n") -> list[dict[str, Any]]:
    return await store.postings("o", namespace, model="m", ch=ch)  # type: ignore[arg-type]


@needs_clickhouse
async def test_the_statement_counts_what_search_ranks_and_follows_a_reset(tmp_path: Path) -> None:
    """One chunk stored before the view has no posting, a retired version and a chunk
    with no vector are counted on neither side, and a chunk row stored twice counts
    once. Fails when the block's two counts are not the live chunks with a vector and
    their stored chunk rows, when the state is not the `terms` row's, when the last
    check's counts are not that row's, and when a reset reads as pending before it was
    asked for or after the worker deleted for it."""
    ch = _db(
        tmp_path,
        before=(_chunk("old", "stored before the view"),),
        after=(
            _chunk("guide", "alpha beta alpha", context="Guide"),
            _chunk("guide", "gamma delta", context="Guide", idx=1),
            _chunk("retired", "a version a later write replaced", version=3),
            _chunk("bare", "a chunk with no vector", dim=0),
        ),
    )
    ch.create(ddl("chunk_supersessions"))
    await ch.execute(
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        "doc_version, superseded_at) VALUES ('o', 'n', 'm', 'retired', 3, now())"
    )
    # The guide's first chunk row once more, as a second fill of its batch leaves it.
    await ch.execute(
        "INSERT INTO loom.chunk_terms (org, namespace, term, version_id, chunk_idx, source_uri, "
        "doc_version, user_id) SELECT org, namespace, term, version_id, chunk_idx, source_uri, "
        "doc_version, user_id FROM loom.chunk_terms "
        "WHERE term = '' AND source_uri = 'guide' AND chunk_idx = 0"
    )
    stored = await ch.query_all(
        "SELECT count() AS n FROM loom.chunk_terms WHERE term = '' AND source_uri = 'guide'"
    )
    assert int(stored[0]["n"]) == 3  # the sentinel: the second row landed

    unchecked = {
        "namespace": "n",
        "state": "none",
        "chunk_rows": 2,
        "rankable_chunks": 3,
        "checked_at": None,
        "filled_by_last_check": 0,
        "orphans_found_by_last_check": 0,
        "reset_requested_at": None,
    }
    assert await _postings(ch) == [unchecked]

    assert await _step(ch) == "filled"
    [filling] = await _postings(ch)
    assert (filling["state"], filling["chunk_rows"], filling["rankable_chunks"]) == (
        "filling",
        3,
        3,
    )
    assert filling["filled_by_last_check"] == 1 and filling["checked_at"] is not None
    assert await _step(ch, later_s=terms.COMPLETE_HOLD_SECONDS) == "complete"
    [complete] = await _postings(ch)
    assert (complete["state"], complete["filled_by_last_check"]) == ("complete", 0)
    assert complete["checked_at"] >= filling["checked_at"]
    assert complete["reset_requested_at"] is None

    await store.request_terms_reset("o", "n", actor="process:cli:test", ch=ch)  # type: ignore[arg-type]
    [asked] = await _postings(ch)
    assert asked["state"] == "complete" and asked["reset_requested_at"] is not None
    assert await _step(ch) == "reset"
    [marked] = await _postings(ch)
    assert (marked["state"], marked["chunk_rows"]) == ("filling", 3)
    assert marked["reset_requested_at"] == asked["reset_requested_at"]
    # The reset's row holds no check's counts, so the block reports no check.
    assert marked["checked_at"] is None
    assert await _step(ch, later_s=terms.RESET_HOLD_SECONDS) == "filled"
    [refilled] = await _postings(ch)
    assert (refilled["state"], refilled["chunk_rows"], refilled["rankable_chunks"]) == (
        "filling",
        3,
        3,
    )
    # The sweep after the delete writes every chunk's postings, the retired version's too.
    assert refilled["reset_requested_at"] is None and refilled["filled_by_last_check"] == 4
    assert await _step(ch, later_s=terms.COMPLETE_HOLD_SECONDS) == "complete"
    [again] = await _postings(ch)
    assert (again["state"], again["reset_requested_at"]) == ("complete", None)


@needs_clickhouse
async def test_the_statement_reads_one_org_and_lists_the_largest_namespace_first(
    tmp_path: Path,
) -> None:
    """Fails when a report counts the chunk rows or reads the state of another org or,
    for one namespace, of another namespace; when the namespaces of an org are not
    ordered by their rankable chunks; and when a namespace that holds only a state row
    or only postings is left out."""
    ch = _db(
        tmp_path,
        after=(
            _chunk("guide", "alpha beta"),
            _chunk("guide", "gamma delta", idx=1),
            _chunk("notes", "epsilon zeta", namespace="small"),
        ),
    )
    ch.create(ddl("chunk_supersessions"))
    await ch.execute(_terms_row("n", 1, 0, org="other"))
    await ch.execute(_terms_row("leftover", 2, 0))
    for org, namespace, slot, value in (
        ("other", "n", terms.TERMS, terms.COMPLETE),
        ("o", "asked", terms.TERMS_RESET, ""),
    ):
        await ch.execute(
            "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, written_at) "
            f"VALUES ('{org}', '{namespace}', '{slot}', '{value}', now64(3))"
        )

    rows = await _postings(ch, None)
    assert [(r["namespace"], r["state"], r["chunk_rows"], r["rankable_chunks"]) for r in rows] == [
        ("n", "none", 2, 2),
        ("small", "none", 1, 1),
        ("asked", "none", 0, 0),
        ("leftover", "none", 1, 0),
    ]
    assert [r["reset_requested_at"] is not None for r in rows] == [False, False, True, False]
    [one] = await _postings(ch, "small")
    assert (one["namespace"], one["chunk_rows"], one["rankable_chunks"]) == ("small", 1, 1)
    assert await _postings(ch, "absent") == []
    assert await store.postings("nobody", None, model="m", ch=ch) == []  # type: ignore[arg-type]
