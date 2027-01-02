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
        bound = re.search(r"\(([\w, ]+)\) > \(([$\d,:a-z ]+)\)", sql)
        columns = re.search(r"ORDER BY ([\w., ]+) LIMIT \$(\d+)", sql)
        assert columns is not None
        order = [c.strip().split(".")[-1] for c in columns.group(1).split(",")]

        def kept(r: dict[str, Any]) -> bool:
            ns = r["namespace"]
            if (scope is not None and ns not in scope) or (user and r["user_id"] != user):
                return False
            if ns in hidden or (prefix and ns.startswith(prefix) and ns not in readable):
                return False
            if bound is None:
                return True
            after = [args[int(n.strip().split("::")[0][1:]) - 1] for n in bound.group(2).split(",")]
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


def _record(ns: str, schema: str, key: str, rid: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": ns,
        "schema_id": "00000000-0000-0000-0000-000000000010",
        "schema_name": schema,
        "memory_key": key,
        "memory_id": None,
        "record_id": rid,
        "identity_agent": "desk",
        "user_id": "u1",
        "session_id": "-",
        "record_json": f'{{"k":"{ns}/{schema}/{key}"}}',
        "status": "active",
        "valid_at": None,
        "valid_to": None,
        "version": 1,
        "created_at": _AT,
        "updated_at": _AT,
        "tombstoned_at": None,
        "source_class": "asserted",
        "published_label": {},
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
        **kw,
    }


class _NonActiveRecords:
    """ClickHouse's unkeyed, superseded and tombstoned records past `a0..a3` in `RECORD_KEY`
    order, filtered by `shown_hidden` and `include_tombstoned`."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, sql: str, params: dict[str, Any], **_k: Any) -> list[Any]:
        assert "FROM loom.memory_records FINAL" in sql
        exclude_tomb = "tombstoned_at IS NULL AND status != 'tombstoned'" in sql
        hidden = params.get("shown_hidden", [])
        after = [params["a0"], params["a1"], params["a2"], params["a3"]] if "a0" in params else None
        found = []
        for r in self.rows:
            if r["namespace"] in hidden:
                continue
            if exclude_tomb and (r["tombstoned_at"] is not None or r["status"] == "tombstoned"):
                continue
            key = [r["namespace"], r["schema_name"], r["memory_key"], r["record_id"]]
            if after is not None and key <= after:
                continue
            found.append(r)
        found.sort(key=exports.RECORD_KEY.of)
        return found[: params["lim"]]


@pytest.mark.parametrize("limit", [1, 2, 4])
async def test_memory_record_pages_merge_the_heads_and_the_rows_only_clickhouse_holds(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """Active keyed heads from Postgres (both with `published_label` and falling back to
    writer label) merged with ClickHouse's unkeyed, superseded and tombstoned records:
    each visible record once in `RECORD_KEY` order, Postgres winning on duplicate `record_id`,
    and tombstoned rows omitted when `include_tombstoned=False`."""
    rid1 = "00000000-0000-0000-0000-000000000001"
    rid2 = "00000000-0000-0000-0000-000000000002"
    rid3 = "00000000-0000-0000-0000-000000000003"
    rid4 = "00000000-0000-0000-0000-000000000004"
    rid5 = "00000000-0000-0000-0000-000000000005"
    live = [
        _record(
            "eng",
            "contact",
            "k1",
            rid2,
            published_label={"reach_removed": ["hr#0:default_label"]},
        ),
        _record(
            "ops",
            "decision",
            "d1",
            rid5,
            published_label=None,
            reach_removed=["fin#0:default_label"],
        ),
        _record("vault", "contact", "hidden", "00000000-0000-0000-0000-000000000099"),
    ]
    ch_only = [
        _record("eng", "contact", "", rid1),  # unkeyed
        # Stale superseded copy of rid2 in ClickHouse: Postgres head wins.
        _record("eng", "contact", "k1", rid2, status="superseded"),
        _record("eng", "contact", "k2", rid3, status="superseded"),
        _record("eng", "decision", "d0", rid4, status="tombstoned", tombstoned_at=_AT),
        _record("vault", "contact", "", "00000000-0000-0000-0000-000000000098"),
    ]
    monkeypatch.setattr(pg, "fetch", _Authority(live).fetch)
    ch = _NonActiveRecords(ch_only)

    async def read(after: Sequence[Any] | None, n: int) -> list[Any]:
        return await exports.export_memory_record_heads(
            ORG,
            "user_id",
            "u1",
            include_tombstoned=True,
            limit=n,
            shown=Shown(hidden=("vault",)),
            after=after,
            ch=ch,  # type: ignore[arg-type]
        )

    pages = await _walk(read, exports.RECORD_KEY, limit)
    served = [r for p in pages for r in p]
    assert [
        (r["namespace"], r["schema_name"], r["memory_key"], r["record_id"], r["status"])
        for r in served
    ] == [
        ("eng", "contact", "", rid1, "active"),
        ("eng", "contact", "k1", rid2, "active"),
        ("eng", "contact", "k2", rid3, "superseded"),
        ("eng", "decision", "d0", rid4, "tombstoned"),
        ("ops", "decision", "d1", rid5, "active"),
    ]
    assert served[1]["reach_removed"] == ["hr#0:default_label"]
    assert served[4]["reach_removed"] == ["fin#0:default_label"]
    assert all(len(p) <= limit for p in pages)

    live_only = await exports.export_memory_record_heads(
        ORG,
        "user_id",
        "u1",
        include_tombstoned=False,
        limit=10,
        shown=Shown(hidden=("vault",)),
        ch=ch,  # type: ignore[arg-type]
    )
    assert [r["record_id"] for r in live_only] == [rid1, rid2, rid3, rid5]
