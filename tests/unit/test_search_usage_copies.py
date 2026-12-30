"""A search hit's usage counters are its own copy's (`payload._fill_hit_usage`).

A person's kept version stored under the identity of the shared row keeps the shared row's
memory id, in the namespace's derived shadow, beside the shared row in the namespace. The
ledger records a credit under the name its writer addressed, the namespace or the shadow,
so a credit is matched to the served row of the name it was recorded under. One recorded
under the namespace's name counts for a row of its shadow only when that row is not a
kept version, whose id is the shared row's. So neither copy's credits show on the other's
hit: each reader is answered as if the copy it does not read were missing."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_search_requested_versions import (
    KEPT_SET,
    NS,
    ORG,
    SHADOW,
    SHARED_SET,
    _credit,
    _memory_row,
    fact_hit,
    usage,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
]

# The one memory id of the shared row and the person's kept version of it.
X = "00000000-0000-0000-0000-0000000000c3"
# Another row of the shadow, of the set every reader of the namespace reads.
Y = "00000000-0000-0000-0000-0000000000d4"
KEPT = (label_scope.kept_entry("pat"),)
# A removal on the shared row that the person does not hold.
REMOVAL = "finance#1:default_label"

SHARED = _memory_row(NS, "-", X, 0, "a" * 64, "shared", removed=(REMOVAL,))
KEPT_COPY = _memory_row(SHADOW, "-", X, KEPT_SET, "b" * 64, "kept", entries=KEPT)
OTHER = _memory_row(SHADOW, "-", Y, SHARED_SET, "c" * 64, "other", key="k2")


def _scoped(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(_org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.fixture
def person(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The kept version's person, whom the removal on the shared row hides it from."""
    _scoped(
        monkeypatch,
        LabelScope(
            targets=(NS,),
            org=ORG,
            unheld={NS: (REMOVAL,)},
            shadows={SHADOW: (KEPT_SET,)},
            kept={SHADOW: frozenset({KEPT_SET})},
        ),
    )
    yield


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Another reader, who holds the removal and reads the shadow's shared set."""
    _scoped(
        monkeypatch,
        LabelScope(
            targets=(NS,),
            org=ORG,
            shadows={SHADOW: (SHARED_SET,)},
            kept={SHADOW: frozenset({KEPT_SET})},
        ),
    )
    yield


async def test_a_kept_hit_counts_none_of_the_shared_rows_credits(
    person: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a credit recorded for the shared row, which the person does not read,
    shows on the person's kept version: the usage fold's `acted` credit names the shared
    row under the namespace, and a match by target and id gives it to the kept copy."""
    hits = [fact_hit("k", SHADOW)]
    own = _credit(X, "used", 2, SHADOW)
    served = await usage(monkeypatch, hits, SHARED, KEPT_COPY, own, _credit(X, "acted", 3))
    missing = await usage(monkeypatch, [fact_hit("k", SHADOW)], KEPT_COPY, own)
    assert served == missing
    ((counters,), _statements) = served
    assert (counters["used_count"], counters["acted_count"]) == (2, 0)


async def test_a_shared_hit_counts_none_of_a_kept_versions_credits(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a credit recorded for the person's kept version under the shadow shows
    on another reader's hit of the shared row: the reader's hit of another shadow row adds
    the shadow to the names the ledger is read under, and a match by target and id gives
    the kept copy's credits to the shared row."""

    def hits() -> list:  # type: ignore[type-arg]
        return [fact_hit("k", NS), fact_hit("k2", SHADOW)]

    shared_own = _credit(X, "used", 1)
    kept_own = (_credit(X, "used", 4, SHADOW), _credit(X, "harm", 2, SHADOW))
    served = await usage(monkeypatch, hits(), SHARED, OTHER, KEPT_COPY, shared_own, *kept_own)
    missing = await usage(monkeypatch, hits(), SHARED, OTHER, shared_own)
    assert served == missing
    ((counters, _other), _statements) = served
    assert (counters["used_count"], counters["harm_count"]) == (1, 0)


async def test_a_labelled_row_counts_the_credits_recorded_under_its_namespace(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row of the shadow that is not a kept version owns its id, so the credits an
    outcome recorded under the namespace's name count on its hit, beside those recorded
    under the shadow's."""
    credits = (_credit(Y, "used", 3), _credit(Y, "evidence", 1, SHADOW))
    ((counters,), _statements) = await usage(monkeypatch, [fact_hit("k2", SHADOW)], OTHER, *credits)
    assert (counters["used_count"], counters["evidence_count"]) == (3, 2)


async def test_the_postgres_heads_read_names_each_kept_versions_id(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the heads' usage read under the Postgres authority does not answer which
    ids are a kept version's: the match would then give a credit recorded under the
    namespace's name to a person's kept version."""
    from server.core import pg
    from server.memory.store import pg_memory

    calls: list[tuple[str, tuple[object, ...]]] = []

    async def fetch(sql: str, *args: object) -> list[object]:
        calls.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    await pg_memory.usage_rows(ORG, [NS], ["k"])
    ((sql, args),) = calls
    assert "AS kept_mids" in sql and "jsonb_array_elements_text(c.row->'input_namespaces')" in sql
    assert label_scope.PERSON_ENTRY_PREFIX in args and label_scope.KEPT_SUFFIX in args
