"""The Review queue's conflict count on clickhouse-local against the real loom.memory table:
two conflicted rows that name each other are one conflict, a row that several conflicted
rows name back is one conflict with each, and a conflicted row that no conflicted row in
the read scope names back is one conflict on its own. The row count stays beside it.

Under a scope that reads a set of the derived shadow on the caller's own rows alone and
lets in a requested version, the reads beside that count take the caller's own rows of
that set too: the worklist's ranking (`worklist.ranked`) counts what the Review queue
counts and sums the served reads of the copies it lists alone, its stale-verification and
duplicate kinds list no requested version, and the duplicate clusters
(`dedup.find_duplicate_clusters`) hold the duplicates the worklist lists."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import conflicts as conflicts_repo
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


class _LocalCH:
    def __init__(self, *setup: str) -> None:
        self.setup = list(setup)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return run(self.setup, sql, params)


def _id(name: str) -> str:
    """A memory id spelled from a short name, its bytes in hex."""
    return f"00000000-0000-0000-0000-{name.encode().hex().rjust(12, '0')}"


def _row(
    name: str,
    names: list[str],
    *,
    status: str = "conflicted",
    user: str = "-",
    deleted: bool = False,
    captured_by: str | None = None,
) -> str:
    peers = ", ".join(f"'{_id(n)}'" for n in names)
    tombstoned = "now()" if deleted else "NULL"
    # A capture: extracted from a session, written by `captured_by`.
    source, session, actor = ("extracted", "s1", captured_by) if captured_by else ("", "-", "")
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, version, status, conflict_with, tombstoned_at, source_class, actor) VALUES "
        f"('o', 'n', 'a', '{user}', '{session}', 'k-{name}', '{_id(name)}', 1, '{status}', "
        f"[{peers}], {tombstoned}, '{source}', '{actor}')"
    )


async def _counts(
    *rows: str, scope: ReadFilters = WHOLE_NAMESPACE, visible_to: str | None = None
) -> tuple[int, int, int]:
    ch = _LocalCH(ddl("memory"), *rows)
    return await conflicts_repo.count_review(
        "o",
        "n",
        scope=scope,
        visible_to=visible_to,
        ch=ch,  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_three_pairs_that_name_each_other_are_three_conflicts() -> None:
    rows = [_row(a, [b]) for a, b in (("a1", "b1"), ("b1", "a1"), ("a2", "b2"), ("b2", "a2"))]
    rows += [_row("a3", ["b3"]), _row("b3", ["a3", "a3"])]
    assert await _counts(*rows) == (6, 0, 3)


@pytest.mark.asyncio
async def test_a_row_no_conflicted_row_names_back_is_a_conflict_of_its_own() -> None:
    assert await _counts(
        # c1 names a row that is no longer conflicted; d1 names e1, which names nobody.
        _row("c1", ["ff"]),
        _row("ff", ["c1"], status="active"),
        _row("d1", ["e1"]),
        _row("e1", []),
        # A row that names itself.
        _row("aa", ["aa"]),
    ) == (4, 0, 4)


@pytest.mark.asyncio
async def test_a_row_named_back_by_two_rows_is_one_conflict_with_each() -> None:
    assert await _counts(_row("p1", ["q1", "r1"]), _row("q1", ["p1"]), _row("r1", ["p1"])) == (
        3,
        0,
        2,
    )


@pytest.mark.asyncio
async def test_deleted_rows_rows_of_another_status_and_proposals_are_not_conflicts() -> None:
    assert await _counts(
        _row("a1", ["b1"]),
        _row("b1", ["a1"], deleted=True),
        _row("c1", ["a1"], status="superseded"),
        _row("p1", [], status="proposed"),
    ) == (1, 1, 1)
    # A proposal is counted as one, never as a side of a conflict, whatever the two name.
    assert await _counts(_row("c2", ["p2"]), _row("p2", ["c2"], status="proposed")) == (1, 1, 1)


@pytest.mark.asyncio
async def test_a_reader_counts_no_proposal_another_actor_captured() -> None:
    rows = (
        _row("a1", ["b1"]),
        _row("b1", ["a1"]),
        _row("p1", [], status="proposed"),
        _row("p2", [], status="proposed", captured_by="ann"),
        _row("p3", [], status="proposed", captured_by="bob"),
    )
    assert await _counts(*rows) == (2, 3, 1)
    assert await _counts(*rows, visible_to="ann") == (2, 2, 1)


@pytest.mark.asyncio
async def test_a_peer_outside_the_read_scope_leaves_its_row_a_conflict_of_its_own() -> None:
    pinned = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    rows = (_row("a1", ["b1"], user="u1"), _row("b1", ["a1"], user="u2"))
    assert await _counts(*rows) == (2, 0, 1)
    assert await _counts(*rows, scope=pinned) == (1, 0, 1)


# A content hash a requested version names.
_SHA = "c" * 64


def _shadow_row(
    name: str,
    actor: str,
    label: int = 7,
    sha: str = "",
    *,
    status: str = "proposed",
    namespace: str = "n~derived",
    key: str = "",
    session_id: str = "-",
    **columns: str,
) -> str:
    """A row of `status` stored in `namespace`, the derived shadow unless named, under
    label set `label`, written by `actor` with the content hash `sha` and the String
    `columns` given, at `key` (`k-<name>` unless named) in `session_id`."""
    names = "".join(f", {c}" for c in columns)
    values = "".join(f", '{v}'" for v in columns.values())
    entries = "['r1#0']" if label else "[]"
    key = key or f"k-{name}"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_id, version, status, actor, label_set_id, input_namespaces, content_sha256"
        f"{names}) VALUES ('o', '{namespace}', 'a', '-', '{session_id}', '{key}', "
        f"'{_id(name)}', 1, '{status}', '{actor}', {label}, {entries}, '{sha}'{values})"
    )


def _own_and_requested(monkeypatch: pytest.MonkeyPatch, asked: tuple[str, ...] = ("q1",)) -> None:
    """Bind a label scope that reads set 7 of the shadow on `sa:x`'s own rows alone
    (`LabelScope.own_only`) and is named by an open publication request for the version
    of each row of `asked` stored under set 9 with the content `_SHA`."""
    from server.core import label_scope

    async def scope(org: str, targets: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=("n",),
            org="o",
            own_only={"n~derived": frozenset({7})},
            own_actor="sa:x",
            loaded={"n~derived": frozenset({7, 9})},
            requested={
                "n~derived": tuple(label_scope.RequestedRow(_id(a), 9, _SHA, "n") for a in asked)
            },
        )

    monkeypatch.setattr(label_scope, "scope", scope)


# Of the shadow's proposals the scope reads the caller's own of set 7 and the requested
# version of set 9, never another writer's of either set.
_SHADOW_PROPOSALS = (
    _shadow_row("p1", "sa:x"),
    _shadow_row("p2", "sa:y"),
    _shadow_row("q1", "sa:y", 9, _SHA),
    _shadow_row("q2", "sa:y", 9, _SHA),
)


def _served(name: str) -> str:
    """One served read of the shadow row `name`, on a day after the worklist's window
    opens."""
    return (
        "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day, served, "
        f"last_at) VALUES ('o', 'n~derived', '{_id(name)}', 'a', '2026-01-02', 1, "
        "'2026-01-02 00:00:00')"
    )


@pytest.mark.asyncio
async def test_the_callers_own_proposal_and_a_requested_version_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proposals in the derived shadow under a scope that reads set 7 there on the caller's
    own rows alone (`LabelScope.own_only`) and lets in the one version of set 9 an open
    publication request names: the caller's own proposal and the requested one count, as
    the proposals listing serves them (`proposals._pending`), and another writer's of
    either set does not. Fails when the count names no table, which counts neither."""
    _own_and_requested(monkeypatch)
    rows = (_row("a1", ["b1"]), _row("b1", ["a1"]), _row("p0", [], status="proposed"))
    assert await _counts(*rows, *_SHADOW_PROPOSALS) == (2, 3, 1)


@pytest.mark.asyncio
async def test_the_worklist_counts_the_proposals_and_conflicts_the_review_count_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worklist's proposal and conflict kinds take the Review count's predicates
    (`worklist.KIND_SQL`), and under the same scope its totals are the count's: the
    caller's own shadow proposal and the requested version wait in it too, with the served
    reads of the copy it lists and of no other writer's copy of the same key. Fails when
    the worklist's read names no table, which lists neither, when its served read names
    none, which sums no read of the caller's own row, or when that read takes the names
    alone, which sums the other writer's copy too."""
    from datetime import date

    from server.memory.store import worklist

    _own_and_requested(monkeypatch)
    rows = (_row("a1", ["b1"]), _row("b1", ["a1"]), _row("p0", [], status="proposed"))
    # Another writer's copy of `k-p1` in set 7, in a session of its own so the merge keeps
    # both, which the scope does not read.
    theirs = _shadow_row("p3", "sa:y", key="k-p1", session_id="s2")
    served = (_served("p1"), _served("p2"), _served("p3"))
    setup = (
        ddl("memory"),
        ddl("memory_served_daily"),
        *rows,
        *_SHADOW_PROPOSALS,
        theirs,
        *served,
    )
    conflicted, proposed, _ = await _counts(*rows, *_SHADOW_PROPOSALS)
    ranked = await worklist.ranked(
        "o",
        "n",
        date(2026, 1, 1),
        10,
        scope=WHOLE_NAMESPACE,
        ch=_LocalCH(*setup),  # type: ignore[arg-type]
    )
    totals = {r["kind"]: int(r["total"]) for r in ranked}
    assert (totals["conflict"], totals["proposal"]) == (conflicted, proposed) == (2, 3)
    assert {r["memory_key"]: int(r["served_count"]) for r in ranked if r["kind"] == "proposal"} == {
        "k-p0": 0,
        "k-p1": 1,
        "k-q1": 0,
    }
    # Each row keeps the namespace it is stored in.
    assert {r["memory_key"]: r["namespace"] for r in ranked if r["kind"] == "proposal"} == {
        "k-p0": "n",
        "k-p1": "n~derived",
        "k-q1": "n~derived",
    }


# A verified hash the rows' content no longer matches.
_OLD = "d" * 64

# Shadow rows of the kinds that report on the namespace's rows, beside a requested
# proposal: the caller's own stale verification and duplicate of set 7, the requested
# versions of set 9 in the same states, and another writer's duplicate of set 7. A
# duplicate of the target's points at the same canonical.
_REPORTED_ROWS = (
    _shadow_row("q1", "sa:y", 9, _SHA),
    _shadow_row("s1", "sa:x", status="active", verified_by="v", verified_sha256=_OLD),
    _shadow_row("s2", "sa:y", 9, _SHA, status="active", verified_by="v", verified_sha256=_OLD),
    _shadow_row("d0", "sa:y", 0, namespace="n", status="duplicate", duplicate_of=_id("c0")),
    _shadow_row("d1", "sa:x", status="duplicate", duplicate_of=_id("c0")),
    _shadow_row("d2", "sa:y", 9, _SHA, status="duplicate", duplicate_of=_id("c0")),
    _shadow_row("d3", "sa:y", status="duplicate", duplicate_of=_id("c0")),
)


@pytest.mark.asyncio
async def test_the_worklist_lists_no_requested_version_in_a_kind_that_reports_on_the_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A requested version waits as a proposal, as the Review queue counts it, and never
    as a stale verification or a duplicate, kinds that report on the namespace's rows; the
    caller's own rows of those kinds wait there. Fails when those kinds take the whole
    condition, which lists `s2` and `d2`."""
    from datetime import date

    from server.memory.store import worklist

    _own_and_requested(monkeypatch, ("q1", "s2", "d2"))
    ranked = await worklist.ranked(
        "o",
        "n",
        date(2026, 1, 1),
        10,
        scope=WHOLE_NAMESPACE,
        ch=_LocalCH(ddl("memory"), ddl("memory_served_daily"), *_REPORTED_ROWS),  # type: ignore[arg-type]
    )
    keys: dict[str, set[str]] = {}
    for r in ranked:
        keys.setdefault(r["kind"], set()).add(r["memory_key"])
    assert keys == {
        "proposal": {"k-q1"},
        "stale_verification": {"k-s1"},
        "duplicate": {"k-d0", "k-d1"},
    }


@pytest.mark.asyncio
async def test_the_duplicate_clusters_hold_the_duplicates_the_worklist_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`memory.dedup_list`'s clusters read the condition the worklist's duplicate kind
    reads: the caller's own duplicate of a set read on its own rows, no requested version
    and no other writer's. Fails when the clusters' read names no table, which leaves `d1`
    out."""
    from server.memory.store import dedup

    _own_and_requested(monkeypatch, ("q1", "s2", "d2"))
    [cluster] = await dedup.find_duplicate_clusters(
        "o",
        "n",
        ch=_LocalCH(ddl("memory"), *_REPORTED_ROWS),  # type: ignore[arg-type]
    )
    assert cluster.canonical_id == _id("c0")
    assert sorted((d.memory_key, d.memory_id) for d in cluster.dups) == [
        ("k-d0", _id("d0")),
        ("k-d1", _id("d1")),
    ]
