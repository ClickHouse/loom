"""A search hit's usage counters are its own copy's (`payload._fill_hit_usage`).

A person's kept version stored under the identity of the shared row keeps the shared row's
memory id, in the namespace's derived shadow, beside the shared row in the namespace. The
ledger records a credit under the name the credited row is stored in, so a credit counts
for the served row of its id under the name it was recorded under, and for no other. So
neither copy's credits show on the other's hit: each reader is answered as if the copy it
does not read were missing, under ClickHouse and under the Postgres authority alike."""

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
    Head,
    _credit,
    _memory_row,
    fact_hit,
    heads_read,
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


async def test_a_labelled_row_counts_only_the_credits_recorded_under_its_shadow(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A credit under the namespace's name of a labelled row's id is the namespace's row's
    of that id, which another reader can read in place of the labelled row. Fails when it
    counts on the labelled row's hit beside those recorded under the shadow."""
    credits = (_credit(Y, "used", 3), _credit(Y, "evidence", 1, SHADOW))
    ((counters,), _statements) = await usage(monkeypatch, [fact_hit("k2", SHADOW)], OTHER, *credits)
    assert (counters["used_count"], counters["evidence_count"]) == (0, 2)


async def test_under_postgres_a_shared_hit_counts_none_of_a_kept_versions_credits(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the heads answer each (namespace, key) its live ids
    (`pg_memory.usage_rows`), and the ledger is read in ClickHouse. Fails when a credit is
    matched to a hit by target and id: the kept version's credits under the shadow, which
    the reader does not read, show on the reader's hit of the shared row, read beside
    another row of the shadow."""
    heads = (
        Head(NS, "k", X, 0, "a" * 64),
        Head(SHADOW, "k2", Y, SHARED_SET, "c" * 64),
        Head(SHADOW, "k", X, KEPT_SET, "b" * 64),
    )

    def hits() -> list:  # type: ignore[type-arg]
        return [fact_hit("k", NS), fact_hit("k2", SHADOW)]

    own = (_credit(X, "used", 1), _credit(Y, "evidence", 1, SHADOW))
    kept_own = (_credit(X, "used", 4, SHADOW), _credit(X, "harm", 2, SHADOW))
    heads_read(monkeypatch, *heads)
    served = await usage(monkeypatch, hits(), *own, *kept_own)
    heads_read(monkeypatch, *heads[:2])
    missing = await usage(monkeypatch, hits(), *own)
    assert served == missing
    ((counters, other), _statements) = served
    assert (counters["used_count"], counters["harm_count"], other["evidence_count"]) == (1, 0, 2)
