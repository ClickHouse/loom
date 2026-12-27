"""The link writer's statements on clickhouse-local, over the production tables and views
(`server.knowledge.store.item_links`): the keyed reads answer the newest version of each
key, tombstones included, for the owners asked in the org and namespace asked; the
derivation records read their newest version, and a record's relabel writes it again under
the label given, every other column kept, and nothing for an owner with none. A source's retraction marks the current
records it wrote `pending`, then, a page of items at a time, tombstones the live rows of
its asserter classes and every alias and facet value of those items, the end rows, the
owner-keyed aliases and the item-keyed facets with them, and marks the page's records
still pending retracted, last: a
declarer's rows, another source's items and another org's or namespace's rows stay, a
failed statement leaves the records of its page and the pages after it pending for the
retry, which starts at that page and whose link statement sends again the tombstones a
cut attempt wrote past the item's pending record, a record a wave wrote `current`
meanwhile stays for the next run, and a second run writes nothing.

A defect these fail on: a read that keeps an older version of a key or another owner's
rows; a tombstone that skips its end rows or loses its owner's identity; a filter that
reads a replacement's column (`SELECT * REPLACE`); a class term that owns `board:o/70`
for `board:o/7`; a record statement that runs before the rows it selects owners for; a
failure that leaves a record `current` over tombstoned links; a record statement that
retracts an item whose rows landed after the tombstones read; a retry that leaves the end
rows of a cut attempt's tombstone live; a retry that writes again a page a cut attempt
finished. A source's pending items are those whose newest record reads pending, and it
holds items while one reads pending or current; the items with a record version it wrote
past a bound that reads current without a digest part are read with no FINAL. The facet
reads answer the newest version of each key for the owners asked, an item's live values
by field and value, and items' values of one field, a list of items longer than one form
field read in parts. Skips without the clickhouse binary."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params
from server.knowledge.app.item_links_write import SOURCE_ASSERTERS
from server.knowledge.domain import item_links as item_links_domain
from server.knowledge.domain.addresses import key
from server.knowledge.domain.item_links import FAILED_ALONE, RETRACT_PAGE_ROWS, owns
from server.knowledge.store.document_facets import (
    FacetsRecord,
    facets_record,
    item_facets,
    items_facets,
    live_facets,
)
from server.knowledge.store.item_links import (
    derivation_records,
    holds_items,
    live_aliases,
    live_owned,
    pending_items,
    relabel_record,
    retract_source_rows,
    unstamped_since,
)
from tests.unit import item_link_rows
from tests.unit.clickhouse_local import CLICKHOUSE, FieldBoundCH, KeptCH, ddl, view
from tests.unit.item_link_rows import ORG, alias, derivation, facet, link

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NOW_NS = 2_000_000_000_000_000_000
D, E = "kb://docs/d.md", "kb://docs/e.md"
REMOVER = "ops@example.com"


async def _seed(ch: KeptCH, table: str, rows: list[dict[str, Any]]) -> None:
    await item_link_rows.insert(ch, f"loom.{table}", rows)


async def _newest(ch: KeptCH, table: str, key_columns: str, columns: str) -> list[dict[str, Any]]:
    return await ch.query_all(
        f"SELECT {columns} FROM loom.{table} ORDER BY {key_columns}, version DESC "
        f"LIMIT 1 BY {key_columns}"
    )


async def _counts(ch: KeptCH) -> dict[str, int]:
    return {
        t: int((await ch.query_all(f"SELECT count() AS n FROM loom.{t}"))[0]["n"])
        for t in item_link_rows.TABLES
    }


async def test_keyed_reads_answer_the_newest_version_of_each_key(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    await _seed(
        ch,
        "item_links",
        [
            link(D, "kb://docs/b.md", version=1),
            link(D, "kb://docs/b.md", version=2, removed=True),
            link(D, "kb://docs/c.md", version=3),
            link(D, "kb://docs/c.md", ns="team", version=4),
            {**link(D, "kb://docs/c.md", version=9), "org": "globex"},
            link(E, "kb://docs/c.md", version=5),
        ],
    )
    await _seed(
        ch,
        "address_aliases",
        [
            alias(D, "ext:1", D, version=1),
            alias(D, "ext:1", D, version=2, removed=True),
            alias(D, "ext:2", D, version=3),
            alias(E, "ext:3", E, version=4),
        ],
    )
    await _seed(
        ch,
        "item_derivations",
        [
            derivation(D, state="pending", version=1, source_name="docs"),
            derivation(D, state="current", version=2, revision=3, source_name="docs"),
            derivation(E, version=1),
        ],
    )
    links = await live_owned(ORG, "pub", [D], ch=ch)
    assert list(links) == [D]
    by_to = {r.to_address: r for r in links[D].values()}
    assert {to: (r.removed, r.version) for to, r in by_to.items()} == {
        "kb://docs/b.md": (1, 2),
        "kb://docs/c.md": (0, 3),
    }
    b = by_to["kb://docs/b.md"]
    assert (b.from_key, b.to_key) == (key(ORG, D), key(ORG, "kb://docs/b.md"))
    assert isinstance(b.asserted_at, datetime) and b.user_id == "ana"
    aliases = await live_aliases(ORG, "pub", [D, "kb://docs/none.md"], ch=ch)
    assert list(aliases) == [D]
    assert {a.alias_address: (a.removed, a.version) for a in aliases[D].values()} == {
        "ext:1": (1, 2),
        "ext:2": (0, 3),
    }
    [record] = (await derivation_records(ORG, "pub", [D], ch=ch)).values()
    assert (record.state, record.revision, record.source_name, record.version) == (
        "current",
        3,
        "docs",
        2,
    )


async def test_a_relabelled_record_keeps_every_column_but_its_label(tmp_path: Path) -> None:
    """Fails when a record's relabel drops or changes a column it keeps, filters on a
    replaced column, writes a version that does not pass the record's, or writes a record
    for another owner or for an owner with none."""
    ch = item_link_rows.kept(tmp_path)
    await _seed(
        ch,
        "item_derivations",
        [
            derivation(D, state="pending", version=1, source_name="docs"),
            derivation(D, version=2, revision=3, source_name="docs"),
            derivation(E, version=1),
        ],
    )
    read = "SELECT * FROM loom.item_derivations FINAL ORDER BY source_uri"
    before = await ch.query_all(read)
    for uri in (D, "kb://docs/none.md"):
        await relabel_record(
            ORG, "pub", uri, label_set_id=4, reach_removed=["ops#5:public"], now_ns=NOW_NS, ch=ch
        )
    after = await ch.query_all(read)
    relabelled = {"label_set_id": 4, "reach_removed": ["ops#5:public"], "version": NOW_NS}
    assert after == [{**before[0], **relabelled}, before[1]]
    assert (await _counts(ch))["item_derivations"] == 4


async def test_facet_reads_answer_the_newest_version_and_an_items_live_values(
    tmp_path: Path,
) -> None:
    ch = item_link_rows.kept(tmp_path)
    due = {
        **facet(D, "due", "2026-12-01T09:30:00.000Z", value_type="datetime", revision=3),
        "value_time": "2026-12-01 09:30:00.000",
        "explain": '{"input":"metadata.due"}',
    }
    version = {**facet(D, "version", "26.10", value_type="version"), "value_version": [26, 10]}
    await _seed(
        ch,
        "document_facets",
        [
            facet(D, "team", "Billing", version=1),
            facet(D, "team", "Billing", version=2, removed=True),
            facet(D, "team", "Search", version=3),
            due,
            version,
            facet(D, "team", "Other", ns="team"),
            {**facet(D, "team", "Other"), "org": "globex"},
            facet(E, "team", "Billing", version=5),
        ],
    )
    held = await live_facets(ORG, "pub", [D, "kb://docs/none.md"], ch=ch)
    assert list(held) == [D]
    by_value = {k.value: r for k, r in held[D].items()}
    assert {v: (r.removed, r.version) for v, r in by_value.items()} == {
        "Billing": (1, 2),
        "Search": (0, 3),
        "2026-12-01T09:30:00.000Z": (0, 1),
        "26.10": (0, 1),
    }
    assert by_value["2026-12-01T09:30:00.000Z"].value_time == datetime(2026, 12, 1, 9, 30)
    assert by_value["26.10"].value_version == (26, 10)
    assert by_value["Search"].value_type == "keyword" and by_value["Search"].removed_at.year == 1970
    live = await item_facets(ORG, "pub", D, limit=10, ch=ch)
    assert [(f.field, f.value, f.value_type) for f in live] == [
        ("due", "2026-12-01T09:30:00.000Z", "datetime"),
        ("team", "Search", "keyword"),
        ("version", "26.10", "version"),
    ]
    assert (live[0].revision, live[0].explain) == (3, {"input": "metadata.due"})
    assert len(await item_facets(ORG, "pub", D, limit=2, ch=ch)) == 2


async def test_a_facets_record_answers_the_newest_record_and_its_count(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    newest = {
        **derivation(D, revision=4, version=2),
        "profile_digest": "facets=0123456789abcdef",
        "counts": {"facet:rule_unknown": 2, "facet:cap": 1},
    }
    await _seed(
        ch,
        "item_derivations",
        [
            derivation(D, state="pending", revision=3, version=1),
            newest,
            derivation(E, version=1),
            {**newest, "org": "globex", "revision": 9},
        ],
    )
    assert await facets_record(ORG, "pub", D, count="facet:rule_unknown", ch=ch) == FacetsRecord(
        4, "current", "facets=0123456789abcdef", 2
    )
    assert (await facets_record(ORG, "pub", E, count="facet:rule_unknown", ch=ch)) == (
        FacetsRecord(1, "current", "d", 0)
    )
    assert await facets_record(ORG, "pub", "kb://docs/none.md", count="x", ch=ch) is None


async def test_items_facets_of_one_field_answer_each_items_live_values_up_to_limit(
    tmp_path: Path,
) -> None:
    ch = item_link_rows.kept(tmp_path)
    await _seed(
        ch,
        "document_facets",
        [
            facet(D, "team", "Search", version=1),
            facet(D, "team", "Billing", version=1),
            facet(D, "team", "Ads", version=2),
            facet(D, "team", "Ads", version=3, removed=True),
            facet(D, "owner", "ada", version=1),
            facet(E, "team", "Search", version=1),
            facet(E, "team", "Other", ns="team"),
            {**facet(E, "team", "Other"), "org": "globex"},
        ],
    )
    items = [("pub", D), ("pub", E), ("pub", "kb://docs/none.md")]
    assert await items_facets(ORG, items, limit=5, field="team", ch=ch) == {
        ("pub", D): {"team": ["Billing", "Search"]},
        ("pub", E): {"team": ["Search"]},
    }
    assert await items_facets(ORG, items, limit=1, field="team", ch=ch) == {
        ("pub", D): {"team": ["Billing"]},
        ("pub", E): {"team": ["Search"]},
    }
    assert await items_facets(ORG, [], limit=5, field="team", ch=ch) == {}


async def test_items_facets_read_more_items_than_one_form_field_carries_in_parts(
    tmp_path: Path,
) -> None:
    tables = ("document_facets", "document_facet_items")
    ch = FieldBoundCH(tmp_path, *(ddl(t) for t in tables), view("document_facet_items_mv"))
    items = [("pub", f"kb://docs/{i:05d}-{'x' * 40}.md") for i in range(2_000)]
    assert not ch_params.fits(items)
    first, last = items[0][1], items[-1][1]
    await _seed(
        ch,
        "document_facets",
        [facet(first, "team", "Ads"), facet(last, "team", "Search"), facet(last, "owner", "ada")],
    )

    got = await items_facets(ORG, items, limit=5, field="team", ch=ch)

    assert got == {("pub", first): {"team": ["Ads"]}, ("pub", last): {"team": ["Search"]}}
    assert ch.statements > 1


async def _source_world(ch: KeptCH) -> None:
    """d (current record) and e (pending) of the source `docs`; f, whose record is
    retracted; g, another source's; d again in another namespace and another org."""
    await _seed(
        ch,
        "item_links",
        [
            link(D, "kb://docs/x.md", asserter="field:refs", version=1, user="bo"),
            link(D, "kb://docs/y.md", asserter="person:ada", version=1),
            # a key already tombstoned is not written again
            link(D, "kb://docs/z.md", asserter="stated:text", version=1),
            link(D, "kb://docs/z.md", asserter="stated:text", version=2, removed=True),
            # a live version past the clock: the tombstone passes it
            link(E, "kb://docs/x.md", asserter="extractor:docs/r@1", version=NOW_NS + 5),
            link("kb://docs/f.md", "kb://docs/x.md", asserter="field:refs", version=1),
            link("kb://docs/g.md", "kb://docs/x.md", asserter="field:refs", version=1),
            link(D, "kb://docs/x.md", asserter="field:refs", ns="team", version=1),
            {**link(D, "kb://docs/x.md", asserter="field:refs", version=1), "org": "globex"},
        ],
    )
    await _seed(
        ch,
        "address_aliases",
        [
            alias(D, "kb://docs/D.md", D, version=1, user="bo"),
            {**alias(D, "kb://old/d.md", D, version=1), "reason": "moved"},
            alias("kb://docs/g.md", "ext:g", "kb://docs/g.md", version=1),
        ],
    )
    await _seed(
        ch,
        "document_facets",
        [
            facet(D, "team", "Billing", user="bo"),
            # a value already tombstoned is not written again
            facet(D, "team", "Search"),
            facet(D, "team", "Search", version=2, removed=True),
            # a live version past the clock: the tombstone passes it
            facet(E, "team", "Billing", version=NOW_NS + 5),
            facet("kb://docs/g.md", "team", "Billing"),
        ],
    )
    await _seed(
        ch,
        "item_derivations",
        [
            derivation(D, version=1, source_name="docs"),
            derivation(E, state="pending", version=1, source_name="docs"),
            derivation("kb://docs/f.md", state="retracted", version=1, source_name="docs"),
            derivation("kb://docs/g.md", version=1, source_name="other"),
            derivation(D, ns="team", version=1, source_name="docs"),
            {**derivation(D, version=1, source_name="docs"), "org": "globex"},
        ],
    )


async def _retract(ch: Any) -> int:
    return await retract_source_rows(
        ORG,
        "pub",
        "docs",
        SOURCE_ASSERTERS,
        actor=REMOVER,
        now_ns=NOW_NS,
        links_per_item=2_000,
        ch=ch,
    )


async def test_a_source_retraction_tombstones_its_items_rows_and_runs_once(
    tmp_path: Path,
) -> None:
    ch = item_link_rows.kept(tmp_path)
    await _source_world(ch)
    await _retract(ch)
    links = await _newest(
        ch,
        "item_links",
        "org, namespace, owner_uri, asserter, relation, to_key, from_key",
        "org, namespace, owner_uri, asserter, to_address, removed, actor, user_id, version",
    )
    gone = {
        (r["org"], r["namespace"], r["owner_uri"], r["asserter"]): r for r in links if r["removed"]
    }
    assert set(gone) == {
        (ORG, "pub", D, "field:refs"),
        (ORG, "pub", D, "stated:text"),
        (ORG, "pub", E, "extractor:docs/r@1"),
    }
    field = gone[(ORG, "pub", D, "field:refs")]
    assert (field["actor"], field["user_id"], field["to_address"]) == (
        REMOVER,
        "bo",
        "kb://docs/x.md",
    )
    assert int(field["version"]) == NOW_NS
    assert int(gone[(ORG, "pub", E, "extractor:docs/r@1")]["version"]) == NOW_NS + 6
    assert int(gone[(ORG, "pub", D, "stated:text")]["version"]) == 2  # not written again
    ends = await _newest(
        ch,
        "item_link_ends",
        "org, end_key, relation, direction, other_key, namespace, owner_uri, asserter",
        "removed",
    )
    assert sum(r["removed"] for r in ends) == 6  # two end rows per tombstoned link
    field_ends = await ch.query_all(
        "SELECT toString(direction) AS side, removed FROM loom.item_link_ends "
        "WHERE org = {org:String} AND namespace = 'pub' AND owner_uri = {d:String} "
        "AND asserter = 'field:refs' ORDER BY side, version DESC LIMIT 1 BY side",
        {"org": ORG, "d": D},
    )
    assert [(r["side"], r["removed"]) for r in field_ends] == [("in", 1), ("out", 1)]
    for table, key_columns in (
        ("address_aliases", "org, alias_key, namespace, canonical_address, owner_uri"),
        ("address_alias_owners", "org, namespace, owner_uri, alias_key, canonical_address"),
    ):
        aliases = await _newest(
            ch, table, key_columns, "owner_uri, toString(reason) AS reason, removed, actor, user_id"
        )
        assert sorted((a["owner_uri"], a["reason"], a["removed"]) for a in aliases) == [
            (D, "external_key", 1),
            (D, "moved", 1),
            ("kb://docs/g.md", "external_key", 0),
        ]
        assert {(a["actor"], a["user_id"]) for a in aliases if a["removed"]} == {
            (REMOVER, "bo"),
            (REMOVER, "ana"),
        }
    for table, key_columns in (
        ("document_facets", "org, namespace, field, value, source_uri"),
        ("document_facet_items", "org, namespace, source_uri, field, value"),
    ):
        facets = await _newest(
            ch, table, key_columns, "source_uri, value, removed, actor, user_id, version"
        )
        assert sorted(
            (f["source_uri"], f["value"], f["removed"], f["actor"], f["user_id"], int(f["version"]))
            for f in facets
        ) == [
            (D, "Billing", 1, REMOVER, "bo", NOW_NS),
            (D, "Search", 1, "human:ana", "ana", 2),  # not written again
            (E, "Billing", 1, REMOVER, "ana", NOW_NS + 6),
            ("kb://docs/g.md", "Billing", 0, "human:ana", "ana", 1),
        ]
    records = await _newest(
        ch,
        "item_derivations",
        "org, namespace, source_uri",
        "org, namespace, source_uri, toString(state) AS state, actor, version",
    )
    assert {
        (r["org"], r["namespace"], r["source_uri"]): (r["state"], r["actor"]) for r in records
    } == {
        (ORG, "pub", D): ("retracted", REMOVER),
        (ORG, "pub", E): ("retracted", REMOVER),
        (ORG, "pub", "kb://docs/f.md"): ("retracted", "human:ana"),
        (ORG, "pub", "kb://docs/g.md"): ("current", "human:ana"),
        (ORG, "team", D): ("current", "human:ana"),
        ("globex", "pub", D): ("current", "human:ana"),
    }
    before = await _counts(ch)
    await _retract(ch)
    assert await _counts(ch) == before


async def test_a_source_retractions_facet_tombstones_take_their_items_label(
    tmp_path: Path,
) -> None:
    """The item-keyed facet copy holds no label column: a source retraction's facet
    tombstone takes its item's label columns from the item's record, as the derive wrote
    them from the owner head."""
    ch = item_link_rows.kept(tmp_path)
    await _source_world(ch)
    labelled = {"label_set_id": 7, "reach_removed": ["ops#5:public"]}
    await _seed(
        ch, "item_derivations", [{**derivation(D, version=2, source_name="docs"), **labelled}]
    )
    await _retract(ch)
    facets = await _newest(
        ch,
        "document_facets",
        "org, namespace, field, value, source_uri",
        "source_uri, actor, label_set_id, reach_removed",
    )
    assert sorted(
        (f["source_uri"], int(f["label_set_id"]), tuple(f["reach_removed"]))
        for f in facets
        if f["actor"] == REMOVER
    ) == [(D, 7, ("ops#5:public",)), (E, 0, ())]


async def test_the_class_term_owns_what_owns_owns(tmp_path: Path) -> None:
    asserters = ("board:o/7", "board:o/70", "field:x", "person:alice", "person:alice2")
    prefixes = ("board:o/7", "field:", "person:alice")
    ch = item_link_rows.kept(tmp_path)
    await _seed(ch, "item_links", [link(D, f"kb://docs/{a}.md", asserter=a) for a in asserters])
    await _seed(ch, "item_derivations", [derivation(D, source_name="docs")])
    await retract_source_rows(
        ORG, "pub", "docs", prefixes, actor=REMOVER, now_ns=NOW_NS, links_per_item=2_000, ch=ch
    )
    links = await _newest(
        ch,
        "item_links",
        "owner_uri, asserter, relation, to_key, from_key",
        "asserter, removed",
    )
    tombstoned = {r["asserter"] for r in links if r["removed"]}
    assert tombstoned == {a for a in asserters if owns(a, prefixes)}
    assert tombstoned == {"board:o/7", "field:x", "person:alice"}


class _FailsOnce:
    """`ch`, whose first statement into `table` raises; the statements it ran, in order."""

    def __init__(self, ch: KeptCH, table: str) -> None:
        self.ch, self.table, self.ran = ch, table, []
        self.failed = False

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return await self.ch.query_one(sql, params)

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        target = sql.split()[2]
        if target == self.table and not self.failed:
            self.failed = True
            raise ConnectionError("store unavailable")
        self.ran.append(target)
        return await self.ch.execute(sql, params)


async def test_the_records_go_last_so_a_retry_finds_the_items_left(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    await _source_world(ch)
    flaky = _FailsOnce(ch, "loom.address_aliases")
    with pytest.raises(ConnectionError):
        await _retract(flaky)
    # each record reads pending over its tombstoned links, so a sync derives it again
    records = await _newest(
        ch,
        "item_derivations",
        "org, namespace, source_uri",
        "org, namespace, source_uri, toString(state) AS state, actor",
    )
    states = {
        (r["org"], r["namespace"], r["source_uri"]): (r["state"], r["actor"]) for r in records
    }
    assert states[(ORG, "pub", D)] == ("pending", REMOVER)
    assert states[(ORG, "pub", E)] == ("pending", "human:ana")  # pending before: left as it was
    assert {r.removed for r in (await live_owned(ORG, "pub", [D], ch=ch))[D].values()} == {0, 1}
    await _retract(flaky)
    assert flaky.ran == [
        "loom.item_derivations",
        "loom.item_links",
        "loom.item_derivations",
        "loom.item_links",
        "loom.address_aliases",
        "loom.document_facets",
        "loom.item_derivations",
    ]
    aliases = await live_aliases(ORG, "pub", [D], ch=ch)
    assert {a.removed for a in aliases[D].values()} == {1}
    records = await derivation_records(ORG, "pub", [D, E], ch=ch)
    assert {r.state for r in records.values()} == {"retracted"}


async def test_a_retry_sends_again_the_link_tombstones_a_cut_attempt_wrote(
    tmp_path: Path,
) -> None:
    """A cut attempt whose link tombstone reached `item_links` but whose view block was
    lost leaves the end rows live. The retry sends that tombstone again, as it is past the
    item's pending record, so its end rows read removed; an older tombstone, which went
    with its view block, is not written again."""
    ch = item_link_rows.kept(tmp_path)
    await _source_world(ch)
    params = {"org": ORG, "d": D}
    # the cut attempt: the records marked pending, then one tombstone whose ends are lost
    await ch.execute(
        "INSERT INTO loom.item_derivations SELECT * REPLACE ('pending' AS state, "
        f"toUInt64({NOW_NS}) AS version) FROM loom.item_derivations FINAL "
        "WHERE org = {org:String} AND namespace = 'pub' AND source_uri = {d:String}",
        params,
    )
    await _seed(
        ch,
        "item_links",
        [link(D, "kb://docs/x.md", asserter="field:refs", version=NOW_NS, removed=True)],
    )
    await ch.execute(
        "ALTER TABLE loom.item_link_ends DELETE WHERE org = {org:String} "
        "AND owner_uri = {d:String} AND asserter = 'field:refs' AND removed = 1 "
        "SETTINGS mutations_sync = 2",
        params,
    )
    ends = "SELECT removed FROM loom.item_link_ends WHERE org = {org:String} " + (
        "AND namespace = 'pub' AND owner_uri = {d:String} AND asserter = 'field:refs' "
        "ORDER BY direction, version DESC LIMIT 1 BY direction"
    )
    assert [r["removed"] for r in await ch.query_all(ends, params)] == [0, 0]
    await retract_source_rows(
        ORG,
        "pub",
        "docs",
        SOURCE_ASSERTERS,
        actor=REMOVER,
        now_ns=NOW_NS + 100,
        links_per_item=2_000,
        ch=ch,
    )
    assert [r["removed"] for r in await ch.query_all(ends, params)] == [1, 1]
    links = {r.to_address: r for r in (await live_owned(ORG, "pub", [D], ch=ch))[D].values()}
    assert (links["kb://docs/x.md"].removed, links["kb://docs/x.md"].version) == (
        1,
        NOW_NS + 100,
    )
    assert links["kb://docs/z.md"].version == 2  # tombstoned before the record: not again


class _CutAt:
    """`ch`, whose `n`th statement into `table` lands and then raises, as a statement cut
    at its deadline once its rows were written; each statement it ran, as its table and
    the last address of its page."""

    def __init__(self, ch: KeptCH, table: str = "", n: int = 0) -> None:
        self.ch, self.table, self.left = ch, table, n
        self.ran: list[tuple[str, str | None]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return await self.ch.query_one(sql, params)

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        target = sql.split()[2]
        await self.ch.execute(sql, params)
        self.ran.append((target, (params or {}).get("last")))
        if target == self.table:
            self.left -= 1
            if self.left == 0:
                raise TimeoutError("the statement's deadline passed")
        return 0


async def test_each_retry_starts_at_the_page_a_cut_attempt_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four items of the source, a page each. The first call is cut in its second page's
    link statement and the second call in its own second, the third item's: each keeps
    the pages it finished, so the third call writes the third page, sending again the
    tombstone the cut attempt wrote, and the fourth, and nothing of the first two."""
    monkeypatch.setattr(item_links_domain, "RETRACT_PAGE_MAX", 1)
    uris = [f"kb://docs/{n}.md" for n in "abcd"]
    ch = item_link_rows.kept(tmp_path)
    await _seed(ch, "item_links", [link(u, "kb://docs/x.md", asserter="field:refs") for u in uris])
    await _seed(ch, "address_aliases", [alias(u, f"ext:{i}", u) for i, u in enumerate(uris)])
    await _seed(ch, "item_derivations", [derivation(u, source_name="docs") for u in uris])

    async def call(client: Any, now_ns: int) -> None:
        await retract_source_rows(
            ORG,
            "pub",
            "docs",
            SOURCE_ASSERTERS,
            actor=REMOVER,
            now_ns=now_ns,
            links_per_item=RETRACT_PAGE_ROWS,  # a page of one item
            ch=client,
        )

    for now_ns in (NOW_NS, NOW_NS + 10):
        with pytest.raises(TimeoutError):
            await call(_CutAt(ch, "loom.item_links", 2), now_ns)
    records = await derivation_records(ORG, "pub", uris, ch=ch)
    assert [records[u].state for u in uris] == ["retracted", "retracted", "pending", "pending"]
    last = _CutAt(ch)
    await call(last, NOW_NS + 20)
    pages = [(table, page) for table, page in last.ran if page is not None]
    assert pages == [
        (table, page)
        for page in uris[2:]
        for table in (
            "loom.item_links",
            "loom.address_aliases",
            "loom.document_facets",
            "loom.item_derivations",
        )
    ]
    versions = await ch.query_all(
        "SELECT owner_uri, groupArray(version) AS versions FROM (SELECT owner_uri, version "
        "FROM loom.item_links ORDER BY version) GROUP BY owner_uri ORDER BY owner_uri"
    )
    assert {r["owner_uri"]: [int(v) for v in r["versions"]] for r in versions} == {
        uris[0]: [1, NOW_NS],
        uris[1]: [1, NOW_NS, NOW_NS + 10],
        uris[2]: [1, NOW_NS + 10, NOW_NS + 20],
        uris[3]: [1, NOW_NS + 20],
    }
    ends = await _newest(
        ch,
        "item_link_ends",
        "org, end_key, relation, direction, other_key, namespace, owner_uri, asserter",
        "removed",
    )
    assert [r["removed"] for r in ends] == [1] * 8
    aliases = await live_aliases(ORG, "pub", uris, ch=ch)
    assert {a.removed for owned in aliases.values() for a in owned.values()} == {1}
    records = await derivation_records(ORG, "pub", uris, ch=ch)
    assert {r.state for r in records.values()} == {"retracted"}


class _WaveAfter:
    """`ch`, where a sync wave writes once the statement into `table` ran, before the
    statements after it."""

    def __init__(self, ch: KeptCH, table: str, wave: Callable[[], Awaitable[None]]) -> None:
        self.ch, self.table, self.wave = ch, table, wave

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return await self.ch.query_one(sql, params)

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        written = await self.ch.execute(sql, params)
        if sql.split()[2] == self.table:
            await self.wave()
        return written


async def test_a_record_a_wave_wrote_current_meanwhile_is_left_to_the_next_run(
    tmp_path: Path,
) -> None:
    """A wave whose rows and `current` record land after the link and alias statements
    read keeps its record `current`, so the removal's next run tombstones its rows."""
    ch = item_link_rows.kept(tmp_path)
    await _source_world(ch)
    late = NOW_NS + 10

    async def wave() -> None:
        await _seed(
            ch, "item_links", [link(D, "kb://docs/w.md", asserter="field:refs", version=late)]
        )
        await _seed(ch, "address_aliases", [alias(D, "kb://docs/W.md", D, version=late)])
        await _seed(ch, "item_derivations", [derivation(D, version=late, source_name="docs")])

    await _retract(_WaveAfter(ch, "loom.address_aliases", wave))
    records = await derivation_records(ORG, "pub", [D, E], ch=ch)
    assert (records[D].state, records[E].state) == ("current", "retracted")
    live = (await live_owned(ORG, "pub", [D], ch=ch))[D].values()
    assert {r.to_address for r in live if not r.removed} == {"kb://docs/w.md", "kb://docs/y.md"}
    await _retract(ch)  # the removal's next run
    live = (await live_owned(ORG, "pub", [D], ch=ch))[D].values()
    assert {r.to_address for r in live if not r.removed} == {"kb://docs/y.md"}  # a declarer's
    aliases = await live_aliases(ORG, "pub", [D], ch=ch)
    assert {a.removed for a in aliases[D].values()} == {1}
    assert (await derivation_records(ORG, "pub", [D], ch=ch))[D].state == "retracted"


async def test_a_sources_pending_items_and_its_hold_read_the_newest_record(
    tmp_path: Path,
) -> None:
    """The source's pending items are those whose newest record reads pending, in address
    order past an address up to the bound, in its own org and namespace only, leaving out
    one whose derive failed alone at a version from the read's `failed_since` on, when it
    names one; it holds items while one reads pending or current, and none once its
    retraction ran."""
    ch = item_link_rows.kept(tmp_path)
    await _source_world(ch)
    k = "kb://docs/k.md"
    await _seed(
        ch,
        "item_derivations",
        [
            # pending once, current since: no longer pending
            derivation("kb://docs/c.md", state="pending", version=1, source_name="docs"),
            derivation("kb://docs/c.md", state="current", version=2, source_name="docs"),
            derivation("kb://docs/h.md", state="pending", version=1, source_name="docs"),
            # its derive failed alone at version 5
            {
                **derivation(k, state="pending", version=5, source_name="docs"),
                "counts": {FAILED_ALONE: 1},
            },
            derivation(E, ns="team", state="pending", version=1, source_name="docs"),
            {**derivation(E, state="pending", version=1, source_name="docs"), "org": "globex"},
        ],
    )

    async def pending(source: str, limit: int, failed_since: int = 5, after: str = "") -> list[str]:
        return await pending_items(
            ORG, "pub", source, limit=limit, failed_since=failed_since, after=after, ch=ch
        )

    assert await pending("docs", 10) == [E, "kb://docs/h.md"]
    assert await pending("docs", 10, failed_since=6) == [E, "kb://docs/h.md", k]
    assert await pending("docs", 1) == [E]
    assert await pending("docs", 10, failed_since=6, after=E) == ["kb://docs/h.md", k]
    every = await pending_items(ORG, "pub", "docs", limit=10, ch=ch)
    assert every == [E, "kb://docs/h.md", k]
    assert await pending("other", 10) == []
    records = await derivation_records(ORG, "pub", [E, k], ch=ch)
    assert (records[E].failed_alone, records[k].failed_alone) == (False, True)
    assert await holds_items(ORG, "pub", "docs", ch=ch)
    assert await holds_items(ORG, "pub", "other", ch=ch)  # g's record reads current
    assert not await holds_items(ORG, "pub", "gone", ch=ch)
    await _retract(ch)
    assert not await holds_items(ORG, "pub", "docs", ch=ch)
    assert await pending("docs", 10, failed_since=6) == []


async def test_the_records_written_since_a_version_without_a_part_read_with_no_final(
    tmp_path: Path,
) -> None:
    """The record versions the source wrote past a (version, address) position that read
    `current` without the part, by position, a version a later one replaced included,
    since the read has no FINAL and the caller reads each item's newest record; not one
    at the position or before it, a pending one, one holding the part before another
    class's, or another source's, namespace's or org's. Versions one wave wrote alike
    page by address, a position with no address reads its version, and the limit bounds
    the answer."""
    ch = item_link_rows.kept(tmp_path)
    part = "text=served"

    def record(uri: str, digest: str, version: int, **kw: Any) -> dict[str, Any]:
        row = derivation(uri, version=version, **{"source_name": "docs", **kw})
        return {**row, "profile_digest": digest}

    await _seed(
        ch,
        "item_derivations",
        [
            record("kb://docs/a.md", "links=a1", 5),
            record("kb://docs/b.md", "links=a1", 5),
            record("kb://docs/b.md", f"links=a1;{part}", 6),
            record("kb://docs/c.md", "links=a1", 3),
            record("kb://docs/d.md", f"{part};zz=b2", 5),
            record("kb://docs/e.md", "links=a1", 5, state="pending"),
            record("kb://docs/f.md", "links=a1", 5, source_name="other"),
            record("kb://docs/g.md", "links=a1", 5, ns="team"),
            {**record("kb://docs/h.md", "links=a1", 5), "org": "globex"},
            record("kb://docs/i.md", "links=a1", 4),
        ],
    )

    async def since(after: tuple[int, str], limit: int = 10) -> list[tuple[str, int]]:
        return await unstamped_since(ORG, "pub", "docs", part, after, limit=limit, ch=ch)

    a, b = ("kb://docs/a.md", 5), ("kb://docs/b.md", 5)
    c, i = ("kb://docs/c.md", 3), ("kb://docs/i.md", 4)
    assert await since((3, "")) == [c, i, a, b]
    assert await since(c[::-1]) == [i, a, b]
    assert await since(a[::-1]) == [b]
    assert await since(b[::-1]) == []
    assert await since((3, ""), limit=2) == [c, i]
