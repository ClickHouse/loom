"""Repository for loom.knowledge_suite_results: one row per result set a runner
recorded for one content of a memory key under one suite revision
(schemas/migrations/132_knowledge_suite_results.sql).

A row is only inserted, and a read names one memory key and one suite, the head of the
sort key. The sets of a key are read as one aggregate per content hash and revision:
the newest set's columns are taken together, as a tuple, so no read mixes two sets."""

from __future__ import annotations

from typing import Any

from server.core.repo_base import _CHClient, _default_client

_SET_COLUMNS = ("case_ids", "candidate", "baseline", "config", "runner", "recorded_at")
# The set that decides among one content's sets: the newest, and of two recorded at one
# instant the worse, a failed case before a case that could not run. A passing set never
# hides a failing one stored in the same millisecond.
_NEWEST = (
    f"argMax(({', '.join(_SET_COLUMNS)}), "
    "(recorded_at, has(candidate, 'fail'), has(candidate, 'unavailable')))"
)
_SETS = (
    "SELECT content_sha256, suite_revision, sets, failed_sets, "
    + ", ".join(f"newest.{i} AS {name}" for i, name in enumerate(_SET_COLUMNS, 1))
    + ", countEqual(candidate, 'pass') AS passed, countEqual(candidate, 'fail') AS failed, "
    "countEqual(candidate, 'unavailable') AS unavailable FROM ("
    "SELECT content_sha256, suite_revision, count() AS sets, "
    f"countIf(has(candidate, 'fail')) AS failed_sets, {_NEWEST} AS newest "
    "FROM loom.knowledge_suite_results "
    "WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String} "
    "AND suite = {suite:String} "
    "GROUP BY content_sha256, suite_revision "
    # The asked content at the asked revision first; one more row says another exists.
    "ORDER BY content_sha256 = {sha:String} AND suite_revision = {rev:UInt32} DESC "
    "LIMIT 2)"
)


async def insert_set(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """Write one result set, committed before it returns (the answer states it)."""
    ch = ch or _default_client()
    await ch.insert(
        "loom.knowledge_suite_results",
        [row],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def sets_for(
    org: str,
    namespace: str,
    memory_key: str,
    suite: str,
    content_sha256: str,
    revision: int,
    *,
    ch: _CHClient | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """The sets that name `memory_key` under `suite`, grouped by content hash and
    revision. First, the group of `content_sha256` at `revision`, None when it has no
    set: its newest set's columns, that set's cases by outcome (`passed`, `failed`,
    `unavailable`), and how many sets (`sets`) and sets with a failed case
    (`failed_sets`) the group holds. Second, whether any other group exists."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        _SETS,
        params={
            "org": org,
            "ns": namespace,
            "key": memory_key,
            "suite": suite,
            "sha": content_sha256,
            "rev": revision,
        },
    )
    asked = (content_sha256, revision)
    deciding = next(
        (r for r in rows if (r["content_sha256"], int(r["suite_revision"])) == asked), None
    )
    return deciding, len(rows) > (deciding is not None)
