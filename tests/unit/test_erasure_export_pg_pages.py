"""Under the Postgres memory authority, the memory and thread sections of `erasure.export`
read the authority's heads a page at a time past the last key served, and a page of
threads merges in the rows only ClickHouse holds (those an older build stamped deleted).

Postgres is a fake that runs each statement over rows in memory by the statement's own
`$n` placeholders: it refuses a statement whose placeholders and arguments differ, so a
bound numbered after the wrong `Shown` term reads another argument as the key.

A defect these fail on: a page that repeats or drops a row at its edge, a key bound to
the wrong placeholder, and a page of threads that cuts the merged rows anywhere but at
the page's last key.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core import pg
from server.erasure.store import exports
from server.erasure.store.exports import Key, Shown, page_cut
from tests.unit.memory_rows import CONTENT_KEY, sealed

ORG = "acme"
# Hidden from the caller, and a collection it may not read: neither is served.
SHOWN = Shown(hidden=("vault",), collections=("col-open",))
NAMESPACES = ("col-closed", "col-open", "eng", "ops", "vault")
_AT = datetime(2026, 1, 1)


class _Authority:
    """`pg.fetch` over `rows`: each WHERE term the export writes, read by its `$n`."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        used = {int(n) for n in re.findall(r"\$(\d+)", sql)}
        assert used == set(range(1, len(args) + 1)), "a placeholder names no argument"

        def arg(pattern: str) -> Any:
            found = re.search(pattern, sql)
            return None if found is None else args[int(found.group(1)) - 1]

        assert arg(r"WHERE org = \$(\d+)") == ORG
        scope = arg(r"WHERE org = \$1 AND namespace = ANY\(\$(\d+)::text\[\]\)")
        user = arg(r"WHERE org = \$1 AND user_id = \$(\d+)")
        hidden = arg(r"NOT \(namespace = ANY\(\$(\d+)::text\[\]\)\)") or []
        prefix = arg(r"NOT starts_with\(namespace, \$(\d+)\)")
        readable = arg(r"OR namespace = ANY\(\$(\d+)::text\[\]\)\)")
        bound = re.search(r"\(([\w, ]+)\) > \(([$\d, ]+)\)", sql)
        columns = re.search(r"ORDER BY ([\w, ]+) LIMIT \$(\d+)", sql)
        assert columns is not None
        order = [c.strip() for c in columns.group(1).split(",")]

        def kept(r: dict[str, Any]) -> bool:
            ns = r["namespace"]
            if (scope is not None and ns not in scope) or (user and r["user_id"] != user):
                return False
            if ns in hidden or (prefix and ns.startswith(prefix) and ns not in readable):
                return False
            if bound is None:
                return True
            after = [args[int(n.strip()[1:]) - 1] for n in bound.group(2).split(",")]
            return [r[c.strip()] for c in bound.group(1).split(",")] > after

        found = sorted(filter(kept, self.rows), key=lambda r: [r[c] for c in order])
        return found[: args[int(columns.group(2)) - 1]]


Read = Callable[[Sequence[Any] | None, int], Awaitable[list[Any]]]


async def _walk(read: Read, key: Key, limit: int) -> list[list[Any]]:
    """Every page of a read as the handler asks it: `limit + 1` rows past the last key
    served, cut by `page_cut`."""
    pages: list[list[Any]] = []
    after: Sequence[Any] | None = None
    while len(pages) < 30:
        kept, after = page_cut(await read(after, limit + 1), limit, key)
        pages.append(kept)
        if after is None:
            return pages
    raise AssertionError("the walk did not end")


def _head(ns: str, agent: str, key: str) -> dict[str, Any]:
    row = {"memory_type": "fact", "value": f'"{ns}/{agent}/{key}"', "confidence": 1.0}
    return {
        "org": ORG, "namespace": ns, "agent": agent, "user_id": "u1", "session_id": "-",
        "memory_id": f"id-{ns}-{agent}-{key}", "memory_key": key, "version": 1,
        "row": sealed(row), "content_key": CONTENT_KEY,
    }  # fmt: skip


@pytest.mark.parametrize("limit", [1, 2, 3, 7])
@pytest.mark.parametrize(
    ("shown", "served_ns"),
    [
        (SHOWN, ["col-open", "eng", "ops"]),
        (Shown(hidden=("vault",)), ["col-closed", "col-open", "eng", "ops"]),
    ],
    ids=["collections", "hidden"],
)
async def test_memory_heads_page_past_the_last_key_under_any_shown_terms(
    monkeypatch: pytest.MonkeyPatch, limit: int, shown: Shown, served_ns: list[str]
) -> None:
    """A user's heads in every namespace, walked a page at a time: each row the caller is
    shown once, in key order, with and without the collection terms before the bound."""
    keys = [(a, k) for a in ("a", "b") for k in ("k1", "k2")]
    heads = [_head(ns, a, k) for ns in NAMESPACES for a, k in keys]
    monkeypatch.setattr(pg, "fetch", _Authority(heads).fetch)

    async def read(after: Sequence[Any] | None, n: int) -> list[Any]:
        return await exports.export_memory_heads(
            ORG, "user_id", "u1", include_tombstoned=True, limit=n, shown=shown, after=after
        )

    pages = await _walk(read, exports.MEMORY_KEY, limit)
    served = [(r["namespace"], r["agent"], r["memory_key"]) for p in pages for r in p]
    assert served == [(ns, a, k) for ns in served_ns for a, k in keys]
    assert all(len(p) <= limit for p in pages)


def _thread(ns: str, tid: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": ORG, "namespace": ns, "agent": "bot", "user_id": "u1", "thread_id": tid,
        "title": f"{ns}/{tid}", "metadata": "{}", "run_id": "-", "created_at": _AT,
        "updated_at": _AT, **kw,
    }  # fmt: skip


class _StampedThreads:
    """ClickHouse's threads an older build stamped deleted: the rows past `a0`, `a1` and
    not hidden, in key order, `lim` at most."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: dict[str, Any], **_k: Any) -> list[Any]:
        assert "tombstoned_at IS NOT NULL" in sql
        hidden = params.get("shown_hidden", [])
        after = [params["a0"], params["a1"]] if "a0" in params else None
        found = [
            r
            for r in self.rows
            if r["namespace"] not in hidden
            and (after is None or [r["namespace"], r["thread_id"]] > after)
        ]
        found.sort(key=lambda r: (r["namespace"], r["thread_id"]))
        return found[: params["lim"]]


@pytest.mark.parametrize("limit", [1, 2, 4])
async def test_thread_pages_merge_the_heads_and_the_rows_only_clickhouse_holds(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """Live thread heads from the authority and threads ClickHouse holds stamped deleted,
    interleaved in key order, walked a page at a time: every thread once, in key order,
    the stamped ones with their stamp."""
    held = ("eng", "ops", "vault")
    live = [_thread(ns, tid) for ns in held for tid in ("t1", "t3", "t5")]
    stamped = [_thread(ns, tid, tombstoned_at=_AT) for ns in held for tid in ("t2", "t4")]
    monkeypatch.setattr(pg, "fetch", _Authority(live).fetch)
    ch = _StampedThreads(stamped)

    async def read(after: Sequence[Any] | None, n: int) -> list[Any]:
        return await exports.export_conversation_thread_heads(
            ORG,
            "user_id",
            "u1",
            include_tombstoned=True,
            limit=n,
            shown=Shown(hidden=("vault",)),
            after=after,
            ch=ch,  # type: ignore[arg-type]
        )

    pages = await _walk(read, exports.THREAD_KEY, limit)
    served = [(r["namespace"], r["thread_id"], r["tombstoned_at"]) for p in pages for r in p]
    assert served == [
        (ns, f"t{i}", _AT if i % 2 == 0 else None) for ns in ("eng", "ops") for i in range(1, 6)
    ]
    assert all(len(p) <= limit for p in pages)
