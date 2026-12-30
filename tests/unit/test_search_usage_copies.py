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

    async def fetch(
        _ch: object, *, org: str, namespace: str, memory_keys: list[str]
    ) -> dict[tuple[str, str, str], reinforcement.Folded]:
        assert org == ORG
        return {
            (agent, "-", key): reinforcement.Folded(count, datetime(2026, 9, 1), mid)
            for ns, agent, key, mid, count in folds
            if ns == namespace and key in memory_keys
        }

    monkeypatch.setattr(reinforcement, "fetch_reinforcement", fetch)
    ((counters,), _statements) = await usage(monkeypatch, [fact_hit(*hit)], *rows)
    return int(counters["reinforcement_count"])


async def test_a_hit_takes_no_fold_written_for_a_copy_the_read_does_not_serve(
    person: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fold keeps one row for the key in both sessions, written for the copy it folded
    last. Fails when the hidden copy's count, folded last, is served on the person's hit of
    the other (`50`): the read took the largest folded count of the key."""
    assert (
        await _served_count(monkeypatch, ("k", NS), (COPY_A, COPY_B), (NS, "bot", "k", B_ID, 50))
        == 1
    )
    assert (
        await _served_count(monkeypatch, ("k", NS), (COPY_A, COPY_B), (NS, "bot", "k", A_ID, 50))
        == 50
    )


async def test_a_hit_takes_a_fold_row_that_names_no_memory_by_its_identity(
    person: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row a build before the fold stamped the id wrote counts for a row of the
    namespace, as that build serves it, until a refold names its memory."""
    assert (
        await _served_count(monkeypatch, ("k", NS), (COPY_A,), (NS, "bot", "k", NO_MEMORY, 50))
        == 50
    )


async def test_a_fold_row_that_names_no_memory_counts_only_for_its_own_identity(
    person: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when another agent's row of the key, which names no memory, is served on the
    hit of a copy that agent did not write (`50`)."""
    other = (NS, "other", "k", NO_MEMORY, 50)
    assert await _served_count(monkeypatch, ("k", NS), (COPY_A,), other) == 1


async def test_a_shadow_hits_served_count_does_not_move_with_any_fold(
    reader: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row of the derived shadow is served its write-time base: the fold's one row of its
    identity holds whichever copy it folded last, so a count would move with a copy the
    reader is not served. Fails when the hit takes its own fold row (`30`)."""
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
        row = {"namespace": NS, "memory_key": "k", "mids": [A_ID], "kept_mids": []}
        counters = {"pinned": 0, "evidence_count": 1, "reinforcement_base": 1}
        return [{**row, **counters, "writers": [("bot", "-")]}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "usage_rows", heads)
    assert await _served_count(monkeypatch, ("k", NS), (), (NS, "bot", "k", B_ID, 50)) == 1
    assert await _served_count(monkeypatch, ("k", NS), (), (NS, "bot", "k", A_ID, 50)) == 50


async def test_the_postgres_heads_name_the_writer_of_each_copy(
    person: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the heads' read names no (agent, user_id) of the copies it serves: a fold
    row that names no memory would then count for no copy, or for another writer's."""
    from server.core import pg
    from server.memory.store import pg_memory

    async def fetch(sql: str, *args: object) -> list[dict[str, object]]:
        assert "array_agg(c.agent) AS agents, array_agg(c.user_id) AS users" in sql
        row = {"namespace": NS, "memory_key": "k", "mids": [A_ID, B_ID], "kept_mids": []}
        return [{**row, "agents": ["bot", "other"], "users": ["-", "u1"]}]

    monkeypatch.setattr(pg, "fetch", fetch)
    (row,) = await pg_memory.usage_rows(ORG, [NS], ["k"])
    assert row["writers"] == [("bot", "-"), ("other", "u1")]
