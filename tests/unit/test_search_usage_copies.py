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
from datetime import datetime

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.memory.app import reinforcement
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


# The key in two sessions of the namespace: the person reads the copy in `s1`, and the
# removal they do not hold hides the copy in `s2`.
A_ID = "00000000-0000-0000-0000-0000000000a5"
B_ID = "00000000-0000-0000-0000-0000000000b6"
COPY_A = _memory_row(NS, "-", A_ID, 0, "e" * 64, "a", session="s1")
COPY_B = _memory_row(NS, "-", B_ID, 0, "f" * 64, "b", session="s2", removed=(REMOVAL,))
# The id a fold row carries when a build before the fold stamped the id wrote it.
NO_MEMORY = "00000000-0000-0000-0000-000000000000"
# A copy of the shadow's row under a set the reader does not hold.
HIDDEN_COPY = "00000000-0000-0000-0000-0000000000e7"


Fold = tuple[str, str, str, str, int]  # (namespace, agent, key, memory id, count), user '-'


async def _served_count(
    monkeypatch: pytest.MonkeyPatch, hit: tuple[str, str], rows: tuple[str, ...], *folds: Fold
) -> int:
    """The `reinforcement_count` served on a hit of the row at `hit`, (key, stored name),
    over the stored `rows` and the fold's rows `folds`, as `fetch_reinforcement` reads them
    for each name it is asked."""
    (count,) = await _served_counts(monkeypatch, [hit], rows, *folds)
    return count


async def _served_counts(
    monkeypatch: pytest.MonkeyPatch,
    hits: list[tuple[str, str]],
    rows: tuple[str, ...],
    *folds: Fold,
) -> list[int]:
    """The `reinforcement_count` served on each of `hits`, as `_served_count` reads one."""

    async def fetch(
        _ch: object, *, org: str, namespace: str, memory_keys: list[str]
    ) -> dict[tuple[str, str, str, str], reinforcement.Folded]:
        assert org == ORG
        return {
            (agent, "-", key, mid): reinforcement.Folded(count, datetime(2026, 9, 1), mid)
            for ns, agent, key, mid, count in folds
            if ns == namespace and key in memory_keys
        }

    monkeypatch.setattr(reinforcement, "fetch_reinforcement", fetch)
    served, _statements = await usage(monkeypatch, [fact_hit(*hit) for hit in hits], *rows)
    return [int(counters["reinforcement_count"]) for counters in served]


async def test_a_hit_takes_no_fold_written_for_a_copy_the_read_does_not_serve(
    person: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fold keeps a row for each copy of the key, and the person reads the copy in
    `s1`. Fails when the hidden copy's count is served on the person's hit of the other
    (`50`): the read took the largest folded count of the key."""
    copies = (COPY_A, COPY_B)
    assert await _served_count(monkeypatch, ("k", NS), copies, (NS, "bot", "k", B_ID, 50)) == 1
    assert await _served_count(monkeypatch, ("k", NS), copies, (NS, "bot", "k", A_ID, 50)) == 50
    # Both copies folded: the person's hit shows its own copy's count, the hidden one's
    # larger or not.
    for hidden in (3, 80):
        folds = ((NS, "bot", "k", A_ID, 50), (NS, "bot", "k", B_ID, hidden))
        assert await _served_count(monkeypatch, ("k", NS), copies, *folds) == 50


async def test_two_served_copies_of_a_key_show_one_count(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader served the key in both sessions is served the key's count on both hits: the
    largest folded count written for a copy the read serves, whichever copy it was folded
    for, as the hits name no session. Fails when a hit takes only the fold of one copy."""
    hits, rows = [("k", NS), ("k", NS)], (COPY_A, COPY_B)
    for mid in (A_ID, B_ID):
        assert await _served_counts(monkeypatch, hits, rows, (NS, "bot", "k", mid, 50)) == [50, 50]


async def test_a_hit_takes_no_fold_row_that_names_no_memory(
    person: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row a build before the fold stamped the id wrote may be any copy's of its
    identity, the hidden one's too. Fails when the hidden copy's use, folded into such a
    row, is served on the person's hit of the copy they read (`50`)."""
    no_memory = (NS, "bot", "k", NO_MEMORY, 50)
    assert await _served_count(monkeypatch, ("k", NS), (COPY_A, COPY_B), no_memory) == 1


async def test_a_shadow_hits_served_count_does_not_move_with_any_fold(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row of the derived shadow is served its write-time base: the fold's table has no
    label column, so a count would move with a copy the reader is not served. Fails when
    the hit takes its own fold row (`30`)."""
    hit, rows = ("k2", SHADOW), (OTHER,)
    unfolded = await _served_count(monkeypatch, hit, rows)
    own = await _served_count(monkeypatch, hit, rows, (SHADOW, "bot", "k2", Y, 30))
    hidden = await _served_count(monkeypatch, hit, rows, (SHADOW, "bot", "k2", HIDDEN_COPY, 30))
    no_memory = await _served_count(monkeypatch, hit, rows, (SHADOW, "bot", "k2", NO_MEMORY, 30))
    assert unfolded == own == hidden == no_memory == 1


async def test_the_postgres_heads_take_the_fold_of_a_copy_they_serve(
    person: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the copies come from the heads (`pg_memory.usage_rows`)
    and the fold from ClickHouse, by the same rule. Fails when the hidden copy's count is
    served (`50`)."""
    from server.core import pg
    from server.memory.store import pg_memory

    async def heads(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        row = {"namespace": NS, "memory_key": "k", "mids": [A_ID]}
        counters = {"pinned": 0, "evidence_count": 1, "reinforcement_base": 1}
        return [{**row, **counters}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "usage_rows", heads)
    assert await _served_count(monkeypatch, ("k", NS), (), (NS, "bot", "k", B_ID, 50)) == 1
    assert await _served_count(monkeypatch, ("k", NS), (), (NS, "bot", "k", A_ID, 50)) == 50


async def test_under_postgres_two_served_copies_of_a_key_show_one_count(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heads answer the key with the ids of both copies the reader is served, and both
    hits show the key's count, whichever copy the fold was written for."""
    from server.core import pg
    from server.memory.store import pg_memory

    async def heads(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        row = {"namespace": NS, "memory_key": "k", "mids": [A_ID, B_ID]}
        counters = {"pinned": 0, "evidence_count": 1, "reinforcement_base": 1}
        return [{**row, **counters}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "usage_rows", heads)
    hits = [("k", NS), ("k", NS)]
    for mid in (A_ID, B_ID):
        assert await _served_counts(monkeypatch, hits, (), (NS, "bot", "k", mid, 50)) == [50, 50]
