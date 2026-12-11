"""The anchor pool reads the codes first: its inner read ranks by a bare distance, the
one sort ClickHouse serves from the codes, and its outer read settles the row order of
rows that tie on distance. Exact, the inner read takes every row that ties with the
pool's last, so the pool is cut in row order."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.core.vectors import codes_state, patch_parts, quantized_setting
from server.memory.app.search.sql import anchor_pool_sql
from server.settings import settings

_CODES = "vector_search_use_quantized_codes = 1"


@pytest.fixture
def coded(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A server that knows the codes setting, and no reading of its tables yet."""
    monkeypatch.setattr(settings, "vector_search_quantized_codes", True)
    quantized_setting.set_quantized_codes_supported(True)
    codes_state.reset()
    patch_parts.reset()
    yield
    quantized_setting.set_quantized_codes_supported(None)
    codes_state.reset()
    patch_parts.reset()


def _text(statement: str) -> str:
    """A statement without its comment lines, on one line."""
    lines = [ln for ln in statement.splitlines() if not ln.lstrip().startswith("--")]
    return " ".join(" ".join(lines).split())


_INNER = "FROM loom.memory_embeddings AS e FINAL WHERE e.org = {org:String} ORDER BY distance ASC "
_ROW_ORDER = " ) ORDER BY distance ASC, agent, user_id, session_id, memory_key"


def test_codes_first_the_inner_read_has_one_bare_sort_key_and_the_pools_limit(
    coded: None,
) -> None:
    text = _text(anchor_pool_sql("e.org = {org:String}"))
    assert "cosineDistance(e.embedding, {qv:Array(Float32)}) AS distance," in text
    # nothing between the sort and the LIMIT, and no WITH TIES: the shape the codes serve
    assert _INNER + "LIMIT {limit:UInt32}" + _ROW_ORDER + " SETTINGS " in text
    assert text.endswith(_CODES) and text.count("LIMIT") == 1


def _exact_form(text: str) -> None:
    assert _INNER + "LIMIT {limit:UInt32} WITH TIES" + _ROW_ORDER + " LIMIT {limit:UInt32}" in text
    assert "SETTINGS" not in text


def test_a_server_without_the_codes_setting_reads_the_pool_exact() -> None:
    quantized_setting.set_quantized_codes_supported(False)
    try:
        _exact_form(_text(anchor_pool_sql("e.org = {org:String}")))
    finally:
        quantized_setting.set_quantized_codes_supported(None)


def test_the_deployment_switch_off_reads_the_pool_exact(
    coded: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    _exact_form(_text(anchor_pool_sql("e.org = {org:String}")))


def test_the_pools_codes_follow_the_table_it_reads(coded: None) -> None:
    """A patch part on `loom.memory_embeddings`, or a plain column there, turns the codes
    off for the pool as for every other read of the table (`codes_state.codes_apply`)."""
    patch_parts.set_reading(1, "loom.memory_embeddings")
    _exact_form(_text(anchor_pool_sql("e.org = {org:String}")))
    patch_parts.reset()
    codes_state.set_coded(set())  # a reading that found no coded column
    _exact_form(_text(anchor_pool_sql("e.org = {org:String}")))
