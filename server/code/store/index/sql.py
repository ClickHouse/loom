"""SQL fragments and read helpers the code-plane readers share: batched
point reads, the search-scope and branch predicates, the test-path filter
and its Python twin, LIKE escaping, FixedString hash decoding.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from server.code.domain.search_scope import SearchScope
from server.core.ch_params import chunks


def _batched(items: list[Any], size: int) -> list[list[Any]]:
    """An IN list split by item count and serialized UTF-8 size.

    Long compiler-qualified names can exceed the HTTP form-field limit even when
    the list stays within its item count. An oversized singleton stays whole;
    its reader must bind that value in parts.
    """
    return [part for i in range(0, len(items), size) for part in chunks(items[i : i + size])]


async def _gather_batched[T](
    items: list[Any],
    size: int,
    read: Callable[[list[Any]], Awaitable[list[T]]],
    *,
    limit: int = 4,
) -> list[list[T]]:
    """The batches of `_batched(items, size)` read together, at most `limit`
    in flight, results in batch order. For the keyed point reads a request
    makes — each batch a handful of granules — the wall is otherwise the
    number of batches times the round trip. Worker rounds keep their
    sequential loops; concurrency there is load."""
    batches = _batched(items, size)
    if len(batches) <= 1:
        return [await read(b) for b in batches]
    gate = asyncio.Semaphore(max(1, limit))

    async def one(b: list[Any]) -> list[T]:
        async with gate:
            return await read(b)

    return list(await asyncio.gather(*(one(b) for b in batches)))


def _scope_sql(scope: SearchScope | None) -> tuple[str, dict[str, Any]]:
    """`AND <pattern> AND <path filters>` for a leg's WHERE, or ("", {})."""
    if scope is None or not scope.constrained:
        return "", {}
    return scope.where_sql()


def _scope_path_sql(scope: SearchScope | None) -> tuple[str, dict[str, Any]]:
    """Path filters only (code.grep carries its own content predicate)."""
    if scope is None or not scope.has_path_filters:
        return "", {}
    conds, params = scope.path_conditions()
    return " ".join("AND " + c for c in conds), params


def _branch_predicate(branch: str) -> str:
    """The per-namespace branch predicate on `code_pr_history`: a row whose
    `target_branch` is filled must name the namespace's branch; a row with ''
    (not yet placed by the backfill) matches any branch. '' branch = no
    predicate. Rendered into the SQL text; `branch` binds as {branch:String}."""
    if not branch:
        return ""
    return "AND (target_branch = '' OR target_branch = {branch:String})"


# The state row that places a namespace's indexed head in the ledger's clock: value = the
# merge time (unix seconds) of the newest `code_pr_history` change the head contains,
# detail = the head it was resolved for (`server.code.app.index.history_bound`).
HISTORY_UNTIL_KEY = "history_until"


def _head_bound(within_head: bool = True) -> str:
    """The predicate that keeps a `code_pr_history` read inside the namespace's indexed
    head: a change merged after the newest one the head contains does not contribute.
    It applies while the `history_until` row names the current `git_head`; with no row,
    or a row resolved for another head, the read is unbounded. `within_head=False` = no
    predicate, for a read whose purpose is the whole ledger. Rendered into the SQL text;
    it binds the statement's own {org:String} and {ns:String}."""
    if not within_head:
        return ""
    until = f"state_key = '{HISTORY_UNTIL_KEY}'"
    return f"""AND merged_at <= (
                SELECT if(countIf({until}) = 1
                          AND anyIf(detail, {until}) = anyIf(state_value, state_key = 'git_head'),
                          toDateTime(toUInt32OrZero(anyIf(state_value, {until}))),
                          toDateTime('2100-01-01 00:00:00'))
                FROM loom.code_index_state FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND state_key IN ('git_head', '{HISTORY_UNTIL_KEY}'))"""


def is_test_path(path: str) -> bool:
    """The Python twin of `skip_tests_sql` — the same files."""
    p = path or ""
    return (
        p.startswith("tests/")
        or "/tests/" in p
        or "/test/" in p
        or "_test." in p
        or ".test." in p
        or ".spec." in p
    )


def skip_tests_sql(col: str) -> str:
    """The SQL that keeps a read to source files — no `tests/` trees, no
    `*_test.*` / `*.test.*` /
    `*.spec.*` files. Prepend to a WHERE with a leading AND. The `_` of
    `_test.` is escaped: bare, LIKE reads it as any one character and drops
    `latest.cpp` or `src/test.py`, which `is_test_path` keeps."""
    return (
        f" AND NOT (startsWith({col}, 'tests/') OR {col} LIKE '%/tests/%'"
        f" OR {col} LIKE '%/test/%' OR {col} LIKE '%\\\\_test.%'"
        f" OR {col} LIKE '%.test.%' OR {col} LIKE '%.spec.%')"
    )


def like_contains(text: str) -> str:
    """The LIKE pattern that matches exactly the rows whose
    value contains `text` — `%`, `_` and the backslash in the text escaped so
    the gate is a substring test, not a wildcard one."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _hex(value: Any) -> str:
    """A FixedString(64) hash as hex text. The CH client hands FixedString
    back as bytes; str(bytes) is the repr "b'...'", which compares equal to
    itself and so hides the mistake until the value is shown. Decode, strip
    FixedString's NUL padding, never repr."""
    if isinstance(value, bytes | bytearray):
        return bytes(value).decode("ascii", errors="ignore").rstrip("\x00")
    return str(value or "").rstrip("\x00")
