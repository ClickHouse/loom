"""The links read's statements on clickhouse-local over the production tables: each key's
rows in key order, a page past the one before, the newest version of each assertion,
the owner namespaces, the one authority rule and the relations a read skips, the rows
live and holding at a past time and the aliases each item owns; and the index analysis of
each read, which prunes by its key and starts a later page at its position's granule."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params
from server.knowledge.app.item_links_read import LinkScope, StrongOnly, authority_terms
from server.knowledge.domain.addresses import key
from server.knowledge.domain.item_links import (
    LINEAGE_ASSERTER,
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
from tests.fixtures.links.index_analysis import assert_key_read, explain_sql, key_reads
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.ch_fake import RecordingCH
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
    scope = LinkScope(ORG, ("pub",), 0, None, (), None, StrongOnly(frozenset()))  # type: ignore[arg-type]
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
    # Rows under a derived rule's name are skipped, whether pairs name it or not.
    assert seen(await read(ch, skip=["fixes"])) == {("mentions", "out", "kb://docs/b.md")}
    assert await read(ch, pairs=[("fixes", "out")], skip=["fixes"]) == []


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


async def test_end_rows_as_of_reads_the_rows_live_then_and_holding_then(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    hour = timedelta(hours=1)

    def at(to: str, asserted: timedelta, *, version: int = 1, **kw: Any) -> dict[str, Any]:
        removed = kw.pop("removed_after", None)
        a = LinkAssertion(
            "references", SEED, to, Basis.STATED, Authority.STRONG, "stated:text", **kw
        )
        return link_row(
            ItemRef(ORG, "pub", SEED, 1), a, writer("ana"), asserted_at=AT + asserted,
            version=version, removed_at=None if removed is None else AT + removed,
        )  # fmt: skip

    await insert(
        ch,
        "loom.item_links",
        [
            at("kb://docs/early.md", timedelta(0)),
            at("kb://docs/late.md", 2 * hour),
            at("kb://docs/gone.md", timedelta(0)),
            at("kb://docs/gone.md", timedelta(0), version=2, removed_after=hour),
            at("kb://docs/window.md", timedelta(0), valid_from=AT + 4 * hour,
               valid_to=AT + 6 * hour),
        ],
    )  # fmt: skip

    async def seen(when: timedelta, *, holding: bool = False) -> set[str]:
        t = AT + when
        rows = await read(ch, at=t, valid_at=t if holding else None)
        return {r.other_address.removeprefix("kb://docs/") for r in rows}

    assert await seen(-hour) == set()
    # Retracted an hour in: live before, gone after; the newest version is the one tested.
    assert await seen(hour / 2) == {"early.md", "gone.md", "window.md"}
    assert await seen(3 * hour) == {"early.md", "late.md", "window.md"}
    # Holding then: an open end holds at any time, a window only inside it.
    assert await seen(3 * hour, holding=True) == {"early.md", "late.md"}
    assert await seen(5 * hour, holding=True) == {"early.md", "late.md", "window.md"}
    assert await seen(6 * hour, holding=True) == {"early.md", "late.md"}
    assert {r.other_address for r in await read(ch)} == {
        "kb://docs/early.md", "kb://docs/late.md", "kb://docs/window.md"
    }  # fmt: skip


async def test_a_decision_relation_is_served_only_as_lineage_asserted_it(
    tmp_path: Path,
) -> None:
    ch = item_link_rows.kept(tmp_path)
    await insert(
        ch,
        "loom.item_links",
        [
            # as an older replica may have stored it from a field rule
            row("kb://docs/a.md", relation="revises", asserter="field:status"),
            row("kb://docs/b.md", relation="supersedes", asserter="person:ada"),
            row("kb://docs/c.md", relation="decided_in", asserter=LINEAGE_ASSERTER),
            row("kb://docs/d.md", relation="fixes", asserter="field:status"),
            # as a namespace relation an earlier build registered under an inverse wrote it
            row("kb://docs/e.md", relation="revised_by", asserter="field:status"),
        ],
    )
    for authority in ("all", "strong"):
        served = {(r.relation, r.other_address) for r in await read(ch, authority=authority)}
        assert served == {("decided_in", "kb://docs/c.md"), ("fixes", "kb://docs/d.md")}
        for pair in (("revises", "out"), ("revised_by", "out")):
            assert await read(ch, authority=authority, pairs=[pair]) == []


async def test_source_kinds_reads_by_name_and_by_id(tmp_path: Path) -> None:
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("knowledge_sources"))
    drive, crawl = "5f0c1d2e-3a4b-4c5d-8e9f-0a1b2c3d4e5f", "6a1b2c3d-4e5f-4a6b-9c7d-8e9f0a1b2c3d"
    older = "7b2c3d4e-5f6a-4b7c-8d8e-9f0a1b2c3d4e"
    await ch.execute(
        "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, kind, "
        f"source_kind) VALUES ('{ORG}', 'pub', 'drive', '{drive}', 'gdrive', 'gdrive'), "
        # `kind` is '' for a source a build without `source_kind` cannot run.
        f"('{ORG}', 'pub', 'site', '{crawl}', '', 'crawl'), "
        # A build without `source_kind` stores the kind in `kind` alone.
        f"('{ORG}', 'pub', 'wiki', '{older}', 'notion', ''), "
        f"('other', 'pub', 'drive', '{crawl}', '', 'slack')"
    )

    got = await sources.source_kinds(ORG, [("pub", "drive")], [crawl, older], ch=ch)

    assert sorted(got) == [
        ("pub", "drive", drive, "gdrive"),
        ("pub", "site", crawl, "crawl"),
        ("pub", "wiki", older, "notion"),
    ]
    assert await sources.source_kinds(ORG, [], [], ch=ch) == []


# The granules of the index-analysis test's end table: small, so 400 rows fill many.
GRANULE = 16


async def test_each_read_prunes_by_its_key_and_a_page_starts_at_its_position(
    tmp_path: Path,
) -> None:
    """Fails when a statement stops pruning by its primary key, or a later page reads its
    key from the start: a hub's every page would read all its rows."""
    ends = clickhouse_local.ddl("item_link_ends").replace(
        "index_granularity = 1024", f"index_granularity = {GRANULE}"
    )
    ch = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("item_links"),
        ends,
        clickhouse_local.view("item_link_ends_mv"),
        *(clickhouse_local.ddl(t) for t in ("address_aliases", "address_alias_owners")),
        clickhouse_local.view("address_alias_owners_mv"),
    )
    for start in range(0, 400, 100):  # a statement holds a hundred rows
        await insert(
            ch,
            "loom.item_links",
            [row(f"kb://docs/t{i:03d}.md") for i in range(start, start + 100)],
        )
    await insert(ch, "loom.address_aliases", [item_link_rows.alias(SEED, "kb://old/seed.md", SEED)])
    await ch.execute("OPTIMIZE TABLE loom.item_link_ends FINAL")
    rows = await read(ch, per_end=400)

    async def analysed(after: Any) -> list[Any]:
        rec = RecordingCH(strict=False)
        await read(rec, after=after, per_end=21)
        (call,) = rec.calls
        return key_reads(
            r["explain"] for r in await ch.query_all(explain_sql(call.sql), call.params)
        )

    first = await analysed(None)
    assert_key_read(first, "loom.item_link_ends", ("org", "end_key"))
    for n in (21, 200, 380):
        last = rows[n - 1]
        for after in (
            RowPosition(*last.link, last.namespace, last.owner_uri, last.asserter),
            LinkPosition(2, 0, *last.link),
        ):
            (page,) = await analysed(after)
            assert page.keys[:3] == ("org", "end_key", "relation"), page
            assert page.granules <= -(-(400 - n) // GRANULE) + 1 < first[0].granules, (n, page)

    for statement in (
        lambda c: store.alias_rows(ORG, [key(ORG, "kb://old/seed.md")], ["pub"], ch=c),
        lambda c: store.owned_alias_addresses(ORG, {("pub", SEED): [SEED]}, ch=c),
    ):
        rec = RecordingCH(strict=False)
        await statement(rec)
        (call,) = rec.calls
        reads = key_reads(
            r["explain"] for r in await ch.query_all(explain_sql(call.sql), call.params)
        )
        table, prefix = (
            ("loom.address_aliases", ("org", "alias_key"))
            if "address_aliases " in call.sql
            else ("loom.address_alias_owners", ("org", "namespace", "owner_uri"))
        )
        assert_key_read(reads, table, prefix)


async def test_owned_alias_addresses_reads_every_item_in_one_statement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = item_link_rows.kept(tmp_path)
    await insert(
        ch,
        "loom.address_aliases",
        [
            item_link_rows.alias(SEED, "kb/seed", SEED),
            item_link_rows.alias(SEED, "kb/seed-2", SEED),
            item_link_rows.alias(SEED, "kb/old-seed", SEED, version=1),
            item_link_rows.alias(SEED, "kb/old-seed", SEED, version=2, removed=True),
            item_link_rows.alias(SEED, "kb/for-b", "kb://docs/b.md"),  # names another item
            item_link_rows.alias(SEED, "kb/team-seed", SEED, ns="team"),
            item_link_rows.alias("kb://docs/b.md", "kb/b", "kb://docs/b.md"),
            item_link_rows.alias("kb://docs/c.md", "kb/c", "kb://docs/c.md"),  # not asked
        ],
    )
    owners = {
        ("pub", SEED): [SEED],
        ("team", SEED): [SEED],
        ("pub", "kb://docs/b.md"): ["kb://docs/b.md"],
    }

    got = await store.owned_alias_addresses(ORG, owners, ch=ch)

    assert {k: sorted(v) for k, v in got.items()} == {
        ("pub", SEED): ["kb/seed", "kb/seed-2"],
        ("team", SEED): ["kb/team-seed"],
        ("pub", "kb://docs/b.md"): ["kb/b"],
    }
    # The bound is each item's, not the statement's, and takes its first in key order.
    monkeypatch.setattr(store, "ALIASES_READ_MAX", 1)
    bounded = await store.owned_alias_addresses(ORG, owners, ch=ch)
    assert bounded == {k: [min(v, key=lambda a: key(ORG, a))] for k, v in got.items()}
    assert await store.owned_alias_addresses(ORG, {}, ch=ch) == {}


async def test_owned_alias_addresses_binds_a_page_past_one_form_field_in_parts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page's items and names are bound whole: past one form field ClickHouse
    refuses the statement, and the expansion of every hit of the page fails."""
    ch = item_link_rows.kept(tmp_path)
    uris = [f"kb://docs/{'section/' * 18}{i:03d}.md" for i in range(500)]
    aliased = (uris[0], uris[250], uris[-1])
    await insert(
        ch, "loom.address_aliases", [item_link_rows.alias(u, f"{u}.old", u) for u in aliased]
    )
    owners = {("pub", u): [u, f"{u}#copy"] for u in uris}
    bound: list[dict[str, Any]] = []
    query_all = ch.query_all

    async def recorded(sql: str, params: dict[str, Any], **kw: Any) -> list[dict[str, Any]]:
        bound.append(params)
        return await query_all(sql, params, **kw)

    monkeypatch.setattr(ch, "query_all", recorded)
    got = await store.owned_alias_addresses(ORG, owners, ch=ch)

    assert got == {("pub", u): [f"{u}.old"] for u in aliased}
    assert len(bound) > 1
    assert all(ch_params.fits(p["owners"]) and ch_params.fits(p["names"]) for p in bound)
    assert sorted(owner for p in bound for owner in p["owners"]) == sorted(owners)
