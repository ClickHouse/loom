"""The links read's statements on clickhouse-local over the production tables: each key's
rows in key order, a page past the one before, the newest version of each assertion,
the owner namespaces and the one authority rule."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app.item_links_read import LinkScope, StrongOnly, authority_terms
from server.knowledge.domain.addresses import key
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    LinkPosition,
    RowPosition,
)
from server.knowledge.store import item_links as store
from server.knowledge.store import sources
from server.knowledge.store.item_links import link_row
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.item_link_rows import AT, ORG, insert, writer

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

SEED = "kb://docs/seed.md"


def row(
    to: str,
    *,
    owner: str = SEED,
    ns: str = "pub",
    relation: str = "references",
    authority: Authority = Authority.STRONG,
    asserter: str = "stated:text",
    version: int = 1,
    removed: bool = False,
) -> dict[str, Any]:
    a = LinkAssertion(relation, SEED, to, Basis.STATED, authority, asserter)
    return link_row(
        ItemRef(ORG, ns, owner, 1), a, writer("ana"), asserted_at=AT, version=version,
        removed_at=AT if removed else None,
    )  # fmt: skip


def terms(authority: str) -> Any:
    scope = LinkScope(ORG, ("pub",), 0, None, (), None)  # type: ignore[arg-type]
    return authority_terms(scope, authority)  # type: ignore[arg-type]


async def read(ch: Any, *, after: Any = None, authority: str = "all", **kw: Any) -> list[Any]:
    k = key(ORG, SEED)
    args: dict[str, Any] = {"pairs": [], "direction": "both", "per_end": 100, **kw}
    return await store.end_rows(
        ORG, [k], ["pub"], terms=terms(authority), after={k: after} if after else {}, ch=ch, **args
    )


async def test_end_rows_reads_a_key_in_order_a_page_past_the_last(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    targets = [f"kb://docs/t{i}.md" for i in range(6)]
    await insert(
        ch,
        "loom.item_links",
        [
            *(row(t) for t in targets),
            row(targets[0], version=2),  # a newer version of the same assertion
            row(targets[1], removed=True, version=2),  # retracted
            row(targets[2], ns="restricted"),  # an owner namespace the read leaves out
            row(targets[3], asserter="field:x", authority=Authority.LEAD),
        ],
    )

    every = await read(ch)
    assert [r.other_key for r in every] == sorted(r.other_key for r in every)
    assert {r.other_address for r in every} == set(targets) - {targets[1]}
    assert len(every) == 5 + 1  # the lead row of targets[3] is a second row of one link
    assert {(r.direction, r.namespace, r.end_key) for r in every} == {
        ("out", "pub", key(ORG, SEED))
    }
    assert {r.authority for r in every if r.asserter == "field:x"} == {"lead"}

    strong = await read(ch, authority="strong")
    assert all(r.authority == "strong" for r in strong) and len(strong) == 5

    first, rest = every[:2], every[2:]
    last = first[-1]
    position = RowPosition(*last.link, last.namespace, last.owner_uri, last.asserter)
    assert await read(ch, after=position) == rest
    whole = LinkPosition(2, 0, *last.link)
    assert [r.other_key for r in await read(ch, after=whole)] == [r.other_key for r in rest]
    assert len(await read(ch, per_end=2)) == 2


async def test_end_rows_reads_the_stored_pairs_and_directions(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    await insert(
        ch,
        "loom.item_links",
        [row("kb://docs/a.md", relation="fixes"), row("kb://docs/b.md", relation="mentions")],
    )
    other = LinkAssertion(
        "fixes", "kb://docs/c.md", SEED, Basis.STATED, Authority.STRONG, "stated:text"
    )
    await insert(
        ch,
        "loom.item_links",
        [
            link_row(
                ItemRef(ORG, "pub", "kb://docs/c.md", 1),
                other,
                writer("ana"),
                asserted_at=AT,
                version=1,
            )
        ],
    )

    def seen(rows: list[Any]) -> set[tuple[str, str, str]]:
        return {(r.relation, r.direction, r.other_address) for r in rows}

    assert seen(await read(ch, pairs=[("fixes", "out")])) == {("fixes", "out", "kb://docs/a.md")}
    assert seen(await read(ch, pairs=[("fixes", "in")])) == {("fixes", "in", "kb://docs/c.md")}
    assert seen(await read(ch, direction="in")) == {("fixes", "in", "kb://docs/c.md")}
    assert len(await read(ch, direction="out")) == 2


async def test_a_downgraded_extractor_is_served_as_a_lead(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    await insert(
        ch,
        "loom.item_links",
        [
            row("kb://docs/a.md", asserter="extractor:s/r@1"),
            row("kb://docs/b.md", asserter="extractor:s/r@2"),
            row("kb://docs/c.md", asserter="field:x"),
        ],
    )
    scope = LinkScope(
        ORG, ("pub",), 0, None, (), None, StrongOnly(frozenset({("pub", "extractor:s/r@2")}))
    )  # type: ignore[arg-type]
    k = key(ORG, SEED)

    async def served(authority: str) -> dict[str, str]:
        rows = await store.end_rows(
            ORG, [k], ["pub"], pairs=[], direction="both", per_end=10, after={}, ch=ch,
            terms=authority_terms(scope, authority),  # type: ignore[arg-type]
        )  # fmt: skip
        return {r.asserter: r.authority for r in rows}

    assert await served("strong") == {"extractor:s/r@2": "strong", "field:x": "strong"}
    assert await served("all") == {
        "extractor:s/r@1": "lead", "extractor:s/r@2": "strong", "field:x": "strong",
    }  # fmt: skip


async def test_source_kinds_reads_by_name_and_by_id(tmp_path: Path) -> None:
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("knowledge_sources"))
    drive, crawl = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f", "6a1b2c3d-4e5f-4a6b-9c7d-8e9f0a1b2c3d"
    await ch.execute(
        "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, kind) VALUES "
        f"('{ORG}', 'pub', 'drive', '{drive}', 'gdrive'), "
        f"('{ORG}', 'pub', 'site', '{crawl}', 'crawl'), "
        f"('other', 'pub', 'drive', '{crawl}', 'slack')"
    )

    got = await sources.source_kinds(ORG, [("pub", "drive")], [crawl], ch=ch)

    assert sorted(got) == [("pub", "drive", drive, "gdrive"), ("pub", "site", crawl, "crawl")]
    assert await sources.source_kinds(ORG, [], [], ch=ch) == []
