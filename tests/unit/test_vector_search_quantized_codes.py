"""The SETTINGS fragment of a vector-ranked read: the concurrent-read threshold while its
setting is above 0, and the codes-first setting while the deployment switch is on, with a
shortlist of at least the floor."""

from __future__ import annotations

import struct

import pytest

from server.core.vectors import search_settings as search_sql
from server.settings import settings
from tests.unit import clickhouse_local

_NAME = "vector_search_use_quantized_codes"
_CONCURRENT = "merge_tree_min_rows_for_concurrent_read"


@pytest.fixture
def no_concurrency(settings_override) -> None:
    """The codes part of the fragment alone."""
    settings_override(vector_scan_concurrent_read_min_rows=0)


def test_the_switch_off_sends_no_codes_setting(monkeypatch, no_concurrency) -> None:
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    assert search_sql.vector_search_settings(limit=60) == ""
    assert search_sql.vector_search_settings(limit=60, quantized=True) == ""


def test_the_switch_on_adds_the_setting_once_after_the_multiplier(
    monkeypatch, no_concurrency
) -> None:
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    frag = search_sql.vector_search_settings(limit=60, fetch_multiplier=3.0)
    assert frag == f"SETTINGS vector_search_index_fetch_multiplier = 3.0, {_NAME} = 1"


def test_the_concurrent_read_threshold_leads_with_codes_on_and_off(settings_override) -> None:
    """Above 0 the threshold is sent first, whether the codes apply or not; at 0 nothing
    is, and the fragment is the codes part alone."""
    settings_override(vector_search_quantized_codes=True, vector_scan_concurrent_read_min_rows=1024)
    assert search_sql.vector_search_settings(limit=60, fetch_multiplier=5.0) == (
        f"SETTINGS {_CONCURRENT} = 1024, vector_search_index_fetch_multiplier = 5.0, {_NAME} = 1"
    )
    assert search_sql.vector_search_settings(limit=60, quantized=False) == (
        f"SETTINGS {_CONCURRENT} = 1024"
    )
    settings_override(vector_scan_concurrent_read_min_rows=0)
    assert search_sql.vector_search_settings(limit=60, quantized=False) == ""
    assert search_sql.vector_search_settings(limit=60, fetch_multiplier=5.0) == (
        f"SETTINGS vector_search_index_fetch_multiplier = 5.0, {_NAME} = 1"
    )
    assert type(settings).model_fields["vector_scan_concurrent_read_min_rows"].default == 1024


@pytest.mark.parametrize("deployment", [True, False])
@pytest.mark.parametrize("quantized", [None, True, False])
@pytest.mark.parametrize("table", [None, "loom.chunks", "loom.code_summaries"])
@pytest.mark.parametrize("patches", [0, 1])
def test_codes_first_applies_is_the_fragments_decision(
    settings_override, deployment: bool, quantized: bool | None, table: str | None, patches: int
) -> None:
    """Whether the fragment carries the codes flag, on every branch of the deployment
    switch, the caller's `quantized`, a coded or plain table and its patch parts."""
    from server.core.vectors import codes_state, patch_parts

    settings_override(vector_search_quantized_codes=deployment)
    codes_state.set_coded({"loom.chunks.embedding"})
    patch_parts.set_reading(patches, "loom.chunks")
    applies = search_sql.codes_first_applies(quantized=quantized, table=table)
    assert applies == (
        _NAME in search_sql.vector_search_settings(limit=60, quantized=quantized, table=table)
    )
    coded = table != "loom.code_summaries" and not (table and patches)
    assert applies == (deployment and quantized is not False and (quantized or coded))


def test_quantized_reads_use_their_own_smaller_multiplier(monkeypatch, no_concurrency) -> None:
    """The codes-first scan keeps LIMIT x the codes multiplier; with codes off
    the read carries no settings; an explicit caller value still wins."""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    monkeypatch.setattr(settings, "vector_search_quantized_fetch_multiplier", 3.0)
    assert "vector_search_index_fetch_multiplier = 3.0" in search_sql.vector_search_settings(
        limit=60
    )
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    assert search_sql.vector_search_settings(limit=60) == ""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    assert "vector_search_index_fetch_multiplier = 7.0" in search_sql.vector_search_settings(
        limit=60, fetch_multiplier=7.0
    )


def _rescored(limit: int, multiplier: float) -> int:
    """The rows ClickHouse rescores at LIMIT x `multiplier`: it holds the multiplier as a
    Float32 and truncates the product."""
    (as_float32,) = struct.unpack("f", struct.pack("f", multiplier))
    return int(limit * as_float32)


def test_a_short_limit_shortlists_at_least_the_floor(settings_override, no_concurrency) -> None:
    """A codes-first read rescores max(LIMIT x multiplier, the floor) rows: LIMIT 10 at
    x4 would rescore 40, too few to keep the exact top hits."""
    settings_override(vector_search_quantized_codes=True, vector_search_quantized_min_shortlist=90)
    frag = search_sql.vector_search_settings(limit=10, fetch_multiplier=4.0)
    assert frag == f"SETTINGS vector_search_index_fetch_multiplier = 9.05, {_NAME} = 1"
    assert "multiplier = 4.0," in search_sql.vector_search_settings(limit=50, fetch_multiplier=4.0)
    assert search_sql.shortlist_multiplier(0, 3.0) == 90.5
    # 39 x (90 / 39) and 50 x 1.8 shortlist 89 rows in ClickHouse; LIMIT 1 at a floor of
    # 1000 sends 1000, ClickHouse's largest multiplier
    for floor in (1, 90, 1000):
        settings_override(vector_search_quantized_min_shortlist=floor)
        for limit in range(1, floor + 1):
            for multiplier in (1.0, 1.8):
                sent = search_sql.shortlist_multiplier(limit, multiplier)
                assert sent <= 1000.0
                rows = max(floor, _rescored(limit, multiplier))
                assert _rescored(limit, sent) == rows, (floor, limit, multiplier)
    settings_override(vector_search_quantized_min_shortlist=0)
    assert search_sql.shortlist_multiplier(10, 4.0) == 4.0


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_clickhouse_plans_the_floor_at_every_short_limit(settings_override) -> None:
    """The shortlist size in ClickHouse's own plan of the coded read, at every LIMIT up
    to the floor and where LIMIT x multiplier lands on the floor."""
    settings_override(vector_search_quantized_codes=True, vector_search_quantized_min_shortlist=90)
    reads = [(limit, 1.0) for limit in range(1, 91)] + [(50, 1.8), (30, 3.0)]
    explains = [
        "EXPLAIN actions = 1 SELECT memory_key FROM loom.memory_embeddings"
        f" ORDER BY cosineDistance(embedding, {{q:Array(Float32)}}) ASC LIMIT {limit} "
        + search_sql.vector_search_settings(limit=limit, fetch_multiplier=multiplier)
        for limit, multiplier in reads
    ]
    row = (
        "INSERT INTO loom.memory_embeddings (org, namespace, memory_key, embedding,"
        f" memory_key_embedding) VALUES ('o', 'ns', 'k', {clickhouse_local.VECTOR},"
        f" {clickhouse_local.VECTOR})"
    )
    # run() formats the last statement; the others print the same JSON lines
    *first, last = explains
    setup = [*clickhouse_local.EMBEDDINGS, row, *(e + " FORMAT JSONEachRow" for e in first)]
    plan = [line["explain"] for line in clickhouse_local.run(setup, last, {"q": [0.1] * 3072})]
    shortlists = [
        int(plan[i + 1].split()[-1])
        for i, line in enumerate(plan)
        if "(quantized shortlist limit)" in line
    ]
    assert shortlists == [90] * 92


def test_default_is_on_and_a_caller_can_keep_it_out(no_concurrency) -> None:
    """On by default (every vector table is coded); `quantized=False` keeps the flag out
    of one statement whatever the deployment says."""
    assert settings.vector_search_quantized_codes is True
    assert _NAME in search_sql.vector_search_settings(limit=60)
    assert search_sql.vector_search_settings(limit=60, quantized=False) == ""
