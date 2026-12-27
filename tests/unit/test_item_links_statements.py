"""`item_links.statements`: whole owners packed in order into the inserts of one link or
alias write, each owner's new versions before its tombstones, so one owner's swap lands
in one part and one view block. A source's retraction forms its parts at its own
bounds, not the server's million rows, and sizes each page of items so its largest
statement writes about as many rows as a page allows. A record's relabel reads the record
it writes again on every replica's writes."""

from __future__ import annotations

from typing import Any

from server.core.ch import sequential_reads_active
from server.knowledge.app.item_links_write import SOURCE_ASSERTERS
from server.knowledge.domain.item_links import (
    FACET_TABLE,
    LINK_TABLE,
    RETRACT_PAGE_GROWTH,
    RETRACT_PAGE_MAX,
    RETRACT_PAGE_ROWS,
    STATEMENT_BYTES_MAX,
    first_page,
    next_page,
    statements,
)
from server.knowledge.store.item_links import (
    RETRACT_BLOCK_BYTES,
    RETRACT_BLOCK_ROWS,
    relabel_record,
    retract_source_rows,
)
from server.settings.catalog import links_per_item_cap


def rows(owner: str, n: int, *, kind: str, text: int = 0) -> list[dict[str, Any]]:
    return [{"owner_uri": owner, "kind": kind, "n": i, "to_address": "x" * text} for i in range(n)]


def item(owner: str, inserts: int, tombstones: int, *, text: int = 0):
    return (
        rows(owner, inserts, kind="insert", text=text),
        rows(owner, tombstones, kind="tombstone", text=text),
    )


def owners(statement: list[dict[str, Any]]) -> list[str]:
    return list(dict.fromkeys(r["owner_uri"] for r in statement))


def test_an_item_never_spans_two_statements() -> None:
    packed = statements(
        [item("a", 2, 1), item("b", 3, 0), item("c", 2, 2)], rows_max=5, bytes_max=1 << 30
    )
    assert [owners(s) for s in packed] == [["a"], ["b"], ["c"]]
    assert [len(s) for s in packed] == [3, 3, 4]


def test_whole_items_share_a_statement_under_the_bounds() -> None:
    packed = statements(
        [item("a", 1, 1), item("b", 1, 0), item("c", 4, 0)], rows_max=5, bytes_max=1 << 30
    )
    assert [owners(s) for s in packed] == [["a", "b"], ["c"]]


def test_new_versions_come_before_tombstones() -> None:
    packed = statements([item("a", 2, 2), item("b", 1, 3)], rows_max=100, bytes_max=1 << 30)
    for statement in packed:
        for owner in owners(statement):
            kinds = [r["kind"] for r in statement if r["owner_uri"] == owner]
            assert kinds == sorted(kinds, key=lambda k: k == "tombstone")


def test_byte_bound_starts_a_new_statement() -> None:
    big = STATEMENT_BYTES_MAX // 2 + 1
    packed = statements(
        [item("a", 1, 0, text=big), item("b", 1, 0, text=big)],
        rows_max=100,
        bytes_max=STATEMENT_BYTES_MAX,
    )
    assert [owners(s) for s in packed] == [["a"], ["b"]]


def test_an_item_over_the_bound_is_one_statement() -> None:
    packed = statements([item("a", 6, 2), item("b", 1, 0)], rows_max=5, bytes_max=1 << 30)
    assert [(owners(s), len(s)) for s in packed] == [(["a"], 8), (["b"], 1)]


def test_items_with_nothing_to_write_send_nothing() -> None:
    assert statements([item("a", 0, 0)], rows_max=5, bytes_max=1 << 30) == []


async def test_a_source_retraction_forms_parts_at_its_block_bounds_with_no_token() -> None:
    """Each statement selects again what is left, so it is sent with no deduplication
    token: a retry after a cut attempt writes the rest. The records' pending mark goes
    first, then a page's four statements (links, aliases, facets, records), each bound to
    the page's range."""
    sent: list[Any] = []
    pages = iter([{"items": 2, "last": "kb://docs/e.md"}, {"items": 0, "last": ""}])

    class Client:
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            return next(pages)

        async def execute(
            self, sql: str, params: Any = None, *, settings: Any = None, dedup: bool = True
        ) -> int:
            sent.append((settings, dedup, params.get("after"), params.get("last")))
            return 0

    await retract_source_rows(
        "acme",
        "pub",
        "docs",
        SOURCE_ASSERTERS,
        actor="ops@example.com",
        now_ns=1,
        links_per_item=2_000,
        ch=Client(),
    )
    bounds = {
        "min_insert_block_size_rows": RETRACT_BLOCK_ROWS,
        "min_insert_block_size_bytes": RETRACT_BLOCK_BYTES,
    }
    assert sent == [
        (bounds, False, None, None),
        *[(bounds, False, "", "kb://docs/e.md")] * 4,
    ]


async def test_a_record_relabel_reads_the_record_on_every_replicas_writes() -> None:
    """The statement writes again the record its inner read selects: a replica behind the
    record's newest version would write an older one past every version."""
    sequential: list[bool] = []

    class Client:
        async def execute(self, sql: str, params: Any = None, **_: Any) -> int:
            sequential.append(sequential_reads_active())
            return 0

    await relabel_record(
        "acme",
        "pub",
        "kb://docs/d.md",
        label_set_id=4,
        reach_removed=[],
        now_ns=1,
        ch=Client(),  # type: ignore[arg-type]
    )
    assert sequential == [True]


def test_a_first_page_fits_items_at_the_caps_upper_bound() -> None:
    """Fails when the first page of an attempt is sized from a cap an operator lowered: an
    unchanged item keeps the links it holds past the cap, up to the cap's upper bound."""
    cap = links_per_item_cap()
    assert first_page(cap) * 3 * cap <= RETRACT_PAGE_ROWS < (first_page(cap) + 1) * 3 * cap
    assert first_page(RETRACT_PAGE_ROWS) == 1


def test_a_retraction_page_holds_what_its_rows_allow_at_the_last_pages_density() -> None:
    """Fails when a page of dense items could outlast the statement deadline, a page grows
    past `RETRACT_PAGE_GROWTH` times the last one's items, or a page of sparse ones stays
    at the size items at the cap need."""
    floor = first_page(links_per_item_cap())
    assert next_page(floor, RETRACT_PAGE_ROWS, floor=floor) == floor
    assert next_page(1_000, 1_000_000, floor=floor) == RETRACT_PAGE_ROWS * 1_000 // 1_000_000
    assert next_page(1_000, 300_000, floor=floor) == RETRACT_PAGE_GROWTH * 1_000
    assert next_page(10, 10 * 3 * 40_000, floor=floor) == floor  # denser than the cap allows
    assert next_page(floor, 0, floor=floor) == RETRACT_PAGE_GROWTH * floor  # no link at all
    assert next_page(3, 0, floor=floor) == floor  # a short page
    assert next_page(RETRACT_PAGE_MAX, 0, floor=floor) == RETRACT_PAGE_MAX


async def test_each_page_is_read_at_the_size_the_page_before_gives() -> None:
    """Fails when the loop reads a page at any size but what `next_page` gives for the
    items and link rows of the page before: a sparse page, then a dense one, then a
    sparse one."""
    floor = first_page(2_000)
    answered = [(floor, floor * 30), (4 * floor, 4 * floor * 3 * 20_000), (floor, floor * 300)]
    pages = iter([*answered, (0, 0)])
    sizes: list[int] = []
    link_rows = 0

    class Client:
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            nonlocal link_rows
            sizes.append(params["page"])
            items, link_rows = next(pages)
            return {"items": items, "last": f"kb://docs/{len(sizes)}.md"}

        async def execute(
            self, sql: str, params: Any = None, *, settings: Any = None, dedup: bool = True
        ) -> int:
            return link_rows if sql.split()[2] == LINK_TABLE else 0

    await retract_source_rows(
        "acme",
        "pub",
        "docs",
        SOURCE_ASSERTERS,
        actor="ops@example.com",
        now_ns=1,
        links_per_item=2_000,
        ch=Client(),
    )
    assert sizes == [floor, *(next_page(i, r, floor=floor) for i, r in answered)]
    assert sizes == [floor, 4 * floor, floor, 4 * floor]


async def test_a_page_is_sized_from_its_largest_statement() -> None:
    """Fails when a page is sized from its link rows alone: items with many facet values
    and no link would grow each page to `RETRACT_PAGE_MAX` items, and the page's facet
    statement past `RETRACT_PAGE_ROWS`."""
    floor = first_page(2_000)
    pages = iter([(floor, RETRACT_PAGE_ROWS), (floor, RETRACT_PAGE_ROWS // 2), (0, 0)])
    sizes: list[int] = []
    facet_rows = 0

    class Client:
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            nonlocal facet_rows
            sizes.append(params["page"])
            items, facet_rows = next(pages)
            return {"items": items, "last": f"kb://docs/{len(sizes)}.md"}

        async def execute(
            self, sql: str, params: Any = None, *, settings: Any = None, dedup: bool = True
        ) -> int:
            return facet_rows if sql.split()[2] == FACET_TABLE else 0

    await retract_source_rows(
        "acme",
        "pub",
        "docs",
        SOURCE_ASSERTERS,
        actor="ops@example.com",
        now_ns=1,
        links_per_item=2_000,
        ch=Client(),
    )
    assert sizes == [floor, floor, 2 * floor]
