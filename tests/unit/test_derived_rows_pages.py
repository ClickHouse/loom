"""The derived-row reads of a person erasure page by their sort key until a page comes
back short: every edge naming the person's items and every version of a derived row is
read, however many there are, each page starting past the last row of the one before.
The census counts what a page of keys left in one statement.

A defect these fail on: a read capped at one page (the rows past it never judged or
scrubbed), a page that restarts from the first row (a loop or a duplicate), a cursor
taken from a column out of the sort order (a row skipped), or a census statement per
key."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from server.erasure.store import derived_rows
from server.knowledge.domain.document_links import target_key

ORG = "acme"


class PagedCH:
    """Serves a keyset read from `rows`: those whose sort key is past `after`, in order,
    `lim` at most; records each `after` it was asked from."""

    def __init__(self, rows: Sequence[dict[str, Any]], sort: Callable[[dict[str, Any]], Any]):
        self.rows = sorted(rows, key=sort)
        self.sort = sort
        self.afters: list[Any] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        after = params["after"]
        self.afters.append(after)
        past = [r for r in self.rows if self.sort(r) > after and self._wanted(r, params)]
        return past[: params["lim"]]

    @staticmethod
    def _wanted(row: dict[str, Any], params: dict[str, Any]) -> bool:
        if "keys" in params:
            return (row["target_namespace"], row["target_key"]) in set(map(tuple, params["keys"]))
        if "uris" in params:
            return row["to_key"] in params["uris"]
        if "head" in params:
            return int(row["revision"]) < params["head"]
        return True


async def test_every_document_built_from_an_item_is_read_past_the_first_page() -> None:
    item = ("meetings", "zoom://acme/meetings/planning")
    tk = target_key(ORG, *item)
    rows = [
        {
            "target_namespace": item[0],
            "target_key": tk,
            "namespace": "wiki",
            "source_uri": f"wiki://acme/notes/{i:02d}",
        }
        for i in range(5)
    ]
    ch = PagedCH(
        rows, lambda r: (r["target_namespace"], r["target_key"], r["namespace"], r["source_uri"])
    )
    found = await derived_rows.documents_from(ORG, [item], limit=2, ch=ch)  # type: ignore[arg-type]
    assert [d.source_uri for d in found] == [r["source_uri"] for r in rows]
    assert ch.afters == [
        ("", 0, "", ""),
        (item[0], tk, "wiki", "wiki://acme/notes/01"),
        (item[0], tk, "wiki", "wiki://acme/notes/03"),
    ]


async def test_every_memory_edge_into_an_item_is_read_past_the_first_page() -> None:
    uri = "zoom://acme/meetings/planning"
    rows = [{"namespace": "wiki", "from_key": f"notes/{i}", "to_key": uri} for i in range(4)]
    ch = PagedCH(rows, lambda r: (r["namespace"], r["from_key"], r["to_key"]))
    edges = await derived_rows.memory_edges(ORG, [uri], limit=2, ch=ch)  # type: ignore[arg-type]
    assert [e.memory_key for e in edges] == [f"notes/{i}" for i in range(4)]
    # Four rows in pages of two: the third read comes back empty and ends it.
    assert ch.afters[1:] == [("wiki", "notes/1", uri), ("wiki", "notes/3", uri)]


async def test_every_version_of_a_memory_is_read_oldest_first_a_page_at_a_time() -> None:
    rows = [
        {
            "memory_id": "id-a",
            "version": v,
            "value": f"text {v}",
            "redacted": v == 200,
            "tombstoned": False,
        }
        for v in (100, 200, 300)
    ]
    ch = PagedCH(rows, lambda r: (r["version"], r["memory_id"]))
    key = ("wiki", "bot", "-", "-", "notes/ship")
    pages = [p async for p in derived_rows.memory_versions(ORG, key, limit=2, ch=ch)]  # type: ignore[arg-type]
    assert [[v.version for v in p] for p in pages] == [[100, 200], [300]]
    assert pages[0][1].redacted
    assert ch.afters == [(0, ""), (200, "id-a")]


async def test_every_revision_below_a_documents_head_is_read_a_page_at_a_time() -> None:
    rows = [{"revision": r, "title": "Notes", "content": f"text {r}"} for r in range(1, 6)]
    ch = PagedCH(rows, lambda r: r["revision"])
    pages = [
        p
        async for p in derived_rows.document_revisions(
            ORG,
            "wiki",
            "wiki://acme/notes",
            5,
            limit=2,
            ch=ch,  # type: ignore[arg-type]
        )
    ]
    assert [[v.revision for v in p] for p in pages] == [[1, 2], [3, 4]]
    assert pages[1][0].texts == ("Notes", "text 3")
    assert ch.afters == [0, 2, 4]


class CountingCH:
    """Answers each statement the number of keys it bound, and records it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((sql, params))
        return [{"n": len(params["keys"])}]


async def test_the_census_counts_a_page_of_keys_in_one_statement() -> None:
    keys = [("wiki", "bot", "-", "-", f"notes/{i}") for i in range(3)]
    ch = CountingCH()
    assert await derived_rows.memory_left(ORG, [*keys, keys[0]], ch=ch) == 3  # type: ignore[arg-type]
    named = [(keys[0], "id-0", 100), (keys[1], "id-1", 200)]
    assert await derived_rows.versions_left(ORG, named, ch=ch) == 2  # type: ignore[arg-type]
    (whole, erased), (scrub, scrubbed) = ch.calls
    assert erased["keys"] == keys
    assert "(namespace, agent, user_id, session_id, memory_key)" in whole
    assert scrubbed["keys"] == [(*keys[0], "id-0", 100), (*keys[1], "id-1", 200)]
    assert "toString(memory_id), version)" in scrub
    assert await derived_rows.memory_left(ORG, [], ch=ch) == 0  # type: ignore[arg-type]
    assert len(ch.calls) == 2
