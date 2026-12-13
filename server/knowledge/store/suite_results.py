"""Repository for loom.knowledge_suite_results: one row per result set a runner
recorded for one content of a memory key or of a document under one suite revision
(schemas/migrations/133_knowledge_suite_results.sql).

A set about a document holds the document's address in `memory_key` and `document` in
`target_kind`; a set about a memory key holds `memory`
(schemas/migrations/189_knowledge_suite_documents.sql). Keys and addresses are two
spaces: every read names its kind, so a key whose text equals an address reads only its
own sets.

A row is only inserted, and a read names memory keys or addresses, the head of the sort
key. The sets of a key are read as one aggregate per content hash and revision: the
newest set's columns are taken together, as a tuple, so no read mixes two sets.

Under the Postgres authority each read is given `tail`, the backfill's boundary, and
reads only the rows of a build that writes ClickHouse alone stamped at or after it
(`suites.TAIL`); `newest_counts` then also answers `newest_at`, the deciding set's
`recorded_at`, which the merge with Postgres's sets compares."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from datetime import datetime
from typing import Any

from server.core import ch_params
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.store.suites import TAIL

_SET_COLUMNS = ("case_ids", "candidate", "baseline", "config", "runner", "recorded_at")
# The set that decides among one content's sets: the newest, and of two recorded at one
# instant the worse, a failed case before a case that could not run. A passing set never
# hides a failing one stored in the same millisecond.
_DECIDES = "(recorded_at, has(candidate, 'fail'), has(candidate, 'unavailable'))"
_NEWEST = f"argMax(({', '.join(_SET_COLUMNS)}), {_DECIDES})"
# The groups `newest_counts` reads in one statement. A group is one content of a key
# at one revision: a page of 500 keys reaches the bound past 40 groups a key.
_MAX_GROUPS = 20_000  # not a setting: a statement past it is read again in halves
_SCOPE = "org = {org:String} AND namespace = {ns:String} "


def _counts(tail: bool) -> str:
    """The deciding set's outcomes alone: no case id, no baseline, no `config`."""
    newest_at = ", newest_at" if tail else ""
    return (
        "SELECT memory_key, suite, content_sha256, suite_revision, sets, "
        "countEqual(newest, 'pass') AS passed, countEqual(newest, 'fail') AS failed, "
        f"countEqual(newest, 'unavailable') AS unavailable{newest_at} FROM ("
        "SELECT memory_key, suite, content_sha256, suite_revision, count() AS sets, "
        f"argMax(candidate, {_DECIDES}) AS newest"
        + (", max(recorded_at) AS newest_at " if tail else " ")
        + "FROM loom.knowledge_suite_results WHERE "
        + _SCOPE
        + "AND memory_key IN {keys:Array(String)} AND target_kind = {kind:String}"
        + (TAIL.format(stamp="recorded_at") if tail else "")
        + " GROUP BY memory_key, suite, content_sha256, suite_revision "
        "LIMIT {lim:UInt32})"
    )


def _sets(tail: bool) -> str:
    """Each group of one key's sets under one suite: the asked one first, then one more."""
    return (
        "SELECT content_sha256, suite_revision, sets, failed_sets, "
        + ", ".join(f"newest.{i} AS {name}" for i, name in enumerate(_SET_COLUMNS, 1))
        + ", countEqual(candidate, 'pass') AS passed, countEqual(candidate, 'fail') AS failed, "
        "countEqual(candidate, 'unavailable') AS unavailable FROM ("
        "SELECT content_sha256, suite_revision, count() AS sets, "
        f"countIf(has(candidate, 'fail')) AS failed_sets, {_NEWEST} AS newest "
        "FROM loom.knowledge_suite_results WHERE "
        + _SCOPE
        + "AND memory_key = {key:String} AND target_kind = {kind:String} AND suite = {suite:String}"
        + (TAIL.format(stamp="recorded_at") if tail else "")
        + " GROUP BY content_sha256, suite_revision "
        # The asked content at the asked revision first; one more row says another exists.
        "ORDER BY content_sha256 = {sha:String} AND suite_revision = {rev:UInt32} DESC "
        "LIMIT 2)"
    )


class GroupBoundError(RuntimeError):
    """One memory key or address holds more groups of result sets than one statement
    reads."""


async def insert_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write result sets, committed before it returns (the answer states them)."""
    ch = ch or _default_client()
    await ch.insert(
        "loom.knowledge_suite_results",
        rows,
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
    target_kind: str,
    tail: datetime | None = None,
    ch: _CHClient | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """The sets of kind `target_kind` (`memory` or `document`) that name `memory_key`,
    a memory key or a document's address, under `suite`, grouped by content hash and
    revision. First, the group of `content_sha256` at `revision`, None when it has no
    set: its newest set's columns, that set's cases by outcome (`passed`, `failed`,
    `unavailable`), and how many sets (`sets`) and sets with a failed case
    (`failed_sets`) the group holds. Second, whether any other group exists."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "key": memory_key,
        "kind": target_kind,
        "suite": suite,
        "sha": content_sha256,
        "rev": revision,
    }
    if tail is not None:
        params["tail"] = tail
    rows: list[dict[str, Any]] = await ch.query_all(_sets(tail is not None), params=params)
    return split_sets(rows, content_sha256, revision)


def split_sets(
    rows: list[dict[str, Any]], content_sha256: str, revision: int
) -> tuple[dict[str, Any] | None, bool]:
    """`sets_for`'s answer from its rows, the asked group's and at most one other."""
    asked = (content_sha256, revision)
    deciding = next(
        (r for r in rows if (r["content_sha256"], int(r["suite_revision"])) == asked), None
    )
    return deciding, len(rows) > (deciding is not None)


async def newest_counts(
    org: str,
    namespace: str,
    keys: Collection[str],
    *,
    target_kind: str,
    tail: datetime | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The sets of kind `target_kind` (`memory` or `document`) that name any of `keys`,
    memory keys or documents' addresses, grouped by `memory_key`, suite, content hash
    and revision: how many sets the group holds (`sets`) and its newest set's cases by
    outcome (`passed`, `failed`, `unavailable`), the set `sets_for` takes. The keys are
    bound a slice at a time, each under the field limit. A slice with more groups than
    one statement reads is read again in two halves, and one key with more raises: a
    cut read could drop the group that decides a state."""
    client = ch or _default_client()
    sql = _counts(tail is not None)

    async def read(part: list[str], lim: int) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "org": org,
            "ns": namespace,
            "keys": part,
            "kind": target_kind,
            "lim": lim,
        }
        if tail is not None:
            params["tail"] = tail
        rows: list[dict[str, Any]] = await client.query_all(sql, params=params)
        return rows

    return await in_slices(keys, read)


async def in_slices(
    keys: Collection[str], read: Callable[[list[str], int], Awaitable[list[dict[str, Any]]]]
) -> list[dict[str, Any]]:
    """`read(slice, limit)` over `keys` a slice at a time, a slice past `_MAX_GROUPS`
    groups read again in halves, as `newest_counts` reads; also the Postgres read's."""
    out: list[dict[str, Any]] = []
    # The slices still to read, the next one last.
    slices = list(ch_params.chunks(sorted(set(keys))))[::-1]
    while slices:
        part = slices.pop()
        rows = await read(part, _MAX_GROUPS + 1)
        if len(rows) <= _MAX_GROUPS:
            out += rows
        elif len(part) == 1:
            raise GroupBoundError(f"more than {_MAX_GROUPS} groups of result sets for one key")
        else:
            half = len(part) // 2
            slices += [part[half:], part[:half]]
    return out
