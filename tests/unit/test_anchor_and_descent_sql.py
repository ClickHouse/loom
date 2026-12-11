"""The anchor pool's and digest descent's statements, run on clickhouse-local against the
real `loom.memory_embeddings`: rows that hold one value tie on distance, and are taken in row
order however the parts are read, the anchor pool's codes first or exact."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.core.vectors import codes_state, patch_parts, quantized_setting
from server.memory.app.search.sql import anchor_pool_sql, digest_descent_sql
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, VECTOR, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _row(user: str, session: str, key: str = "user_city", scope: str = "private") -> str:
    return (
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id,"
        " memory_key, memory_type, scope, content_excerpt, embedding, memory_key_embedding,"
        " embedding_model, embedding_dim, version) VALUES ('o', 'n', 'a',"
        f" '{user}', '{session}', '{key}', 'semantic', '{scope}', 'Lives in Berlin', {VECTOR},"
        f" {VECTOR}, 'm', 3072, 1)"
    )


def _setup(*rows: str) -> list[str]:
    return [*EMBEDDINGS, *rows]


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


_POOL = {"org": "o", "qv": [0.1] * 3072, "limit": 3}


def test_the_anchor_pool_takes_tied_rows_in_row_order() -> None:
    rows = [_row("u", s) for s in ("s4", "s2", "s3", "s1")]
    got = run(
        _setup(*rows, _row("u", "s1", "user_location")),
        anchor_pool_sql("e.org = {org:String}"),
        _POOL,
    )
    assert [(r["session_id"], r["memory_key"]) for r in got] == [
        ("s1", "user_city"),
        ("s1", "user_location"),
        ("s2", "user_city"),
    ]


def test_codes_first_the_anchor_pool_returns_its_rows_nearest_first_ties_in_row_order(
    coded: None,
) -> None:
    statement = anchor_pool_sql("e.org = {org:String}")
    assert "vector_search_use_quantized_codes = 1" in statement and "WITH TIES" not in statement
    rows = [_row("u", s) for s in ("s4", "s2", "s3", "s1")]
    got = run(_setup(*rows, _row("u", "s1", "user_location")), statement, _POOL)
    # three of the five rows that hold the value: which three is the read's choice,
    # their order is row order
    served = [(r["session_id"], r["memory_key"]) for r in got]
    assert len(served) == 3 and served == sorted(served)
    assert set(served) <= {(s, "user_city") for s in ("s1", "s2", "s3", "s4")} | {
        ("s1", "user_location")
    }
    assert len({r["distance"] for r in got}) == 1


def test_digest_descent_takes_tied_rows_in_row_order() -> None:
    # a shared row sorts after a private one in the table's key, so FINAL reads
    # `user_location` first; only the memory_key tiebreak puts `user_city` first
    rows = [_row("u1", "s1", "user_city", scope="shared"), _row("u1", "s1", "user_location")]
    got = run(
        _setup(*rows),
        digest_descent_sql("org = {org:String}"),
        {"org": "o", "qv": [0.1] * 3072, "k": 2},
    )
    assert [r["memory_key"] for r in got] == ["user_city", "user_location"]
