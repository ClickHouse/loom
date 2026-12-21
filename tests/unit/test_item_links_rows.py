"""The row builders of `server.knowledge.store.item_links`: every column, the keys of the
canonical addresses, the writer's identity, and a round trip through clickhouse-local
where each view writes its copy (two end rows per link, the alias keyed by owner, a
facet value keyed by item)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.addresses import key, person_address
from server.knowledge.domain.item_links import (
    AliasReason,
    Authority,
    Basis,
    DerivationCounts,
    ItemRef,
    LinkAssertion,
    Writer,
    field_asserter,
)
from server.knowledge.store.item_links import (
    ALIAS_COLUMNS,
    DERIVATION_COLUMNS,
    LINK_COLUMNS,
    alias_row,
    derivation_row,
    link_row,
)
from tests.unit import clickhouse_local, item_link_rows

SID = "0b6f3a52-9c1e-4d7a-8e21-5f4c3b2a1d09"
ITEM = ItemRef("acme", "pub", f"kb://docs/a.md#{SID}", revision=4, source_name=SID)
WRITER = Writer(
    actor="process:sync", source_class="derived", agent="sync", user_id="ada", session_id="s1"
)
AT = datetime(2026, 12, 1, 12, 0)
LINK = LinkAssertion(
    relation="closes",
    from_address="kb://docs/a.md",
    to_address=person_address("Ada"),
    basis=Basis.DECLARED,
    authority=Authority.STRONG,
    asserter=field_asserter("owner"),
    attributes={"since": "2026-12-01T00:00:00.000Z"},
)


def test_link_row() -> None:
    row = link_row(ITEM, LINK, WRITER, asserted_at=AT, version=10)
    assert tuple(row) == LINK_COLUMNS
    assert row["owner_uri"] == f"kb://docs/a.md#{SID}"
    assert row["from_key"] == key("acme", "kb://docs/a.md")
    assert row["to_key"] == key("acme", "entity:person/ada")
    assert (row["basis"], row["authority"]) == ("declared", "strong")
    assert row["asserted_revision"] == 4 and row["removed"] == 0
    assert row["valid_from"] == row["valid_to"] == row["removed_at"] == datetime(1970, 1, 1)
    assert {c: row[c] for c in ("agent", "user_id", "session_id", "actor", "source_class")} == {
        "agent": "sync",
        "user_id": "ada",
        "session_id": "s1",
        "actor": "process:sync",
        "source_class": "derived",
    }
    gone = link_row(ITEM, LINK, WRITER, asserted_at=AT, version=11, removed_at=AT)
    assert (gone["removed"], gone["removed_at"]) == (1, AT)


@pytest.mark.parametrize(
    "address",
    [f"kb://docs/b.md#{SID}", " kb://docs/b.md", "HTTPS://Example.com/b", "entity:person/Ada"],
)
def test_a_link_end_that_is_not_canonical_is_refused(address: str) -> None:
    for a in (
        LinkAssertion(**{**_fields(LINK), "from_address": address}),
        LinkAssertion(**{**_fields(LINK), "to_address": address}),
    ):
        with pytest.raises(ValueError, match="^address_not_canonical$"):
            link_row(ITEM, a, WRITER, asserted_at=AT, version=1)


def _fields(a: LinkAssertion) -> dict[str, Any]:
    return {name: getattr(a, name) for name in a.__dataclass_fields__}


def test_alias_and_derivation_rows() -> None:
    alias = alias_row(
        ITEM,
        WRITER,
        alias_address="kb://docs/old-a.md",
        canonical_address="kb://docs/a.md",
        reason=AliasReason.MOVED,
        asserted_at=AT,
        version=10,
    )
    assert tuple(alias) == ALIAS_COLUMNS
    assert alias["alias_key"] == key("acme", "kb://docs/old-a.md")
    assert (alias["reason"], alias["source_name"], alias["owner_uri"]) == (
        "moved",
        SID,
        ITEM.owner_uri,
    )
    record = derivation_row(
        ITEM,
        WRITER,
        content_sha256="ab" * 32,
        profile_version=2,
        profile_digest="d1",
        state="current",
        counts=DerivationCounts(links_written=3, counts={"self_link": 1}),
        version=10,
    )
    assert tuple(record) == DERIVATION_COLUMNS
    assert (record["source_uri"], record["revision"], record["links_written"]) == (
        ITEM.owner_uri,
        4,
        3,
    )
    assert record["counts"] == {"self_link": 1} and "source_class" not in record


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_rows_land_and_each_view_writes_its_copy(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    link = link_row(ITEM, LINK, WRITER, asserted_at=AT, version=10)
    await item_link_rows.insert(ch, "loom.item_links", [link])
    ends = await ch.query_all(
        "SELECT toString(end_key) AS e, toString(direction) AS d, toString(other_key) AS o,"
        " end_address, owner_uri, user_id, actor FROM loom.item_link_ends ORDER BY direction"
    )
    f, t = str(link["from_key"]), str(link["to_key"])
    assert [(r["e"], r["d"], r["o"], r["end_address"]) for r in ends] == [
        (f, "out", t, "kb://docs/a.md"),
        (t, "in", f, "entity:person/ada"),
    ]
    assert {(r["owner_uri"], r["user_id"], r["actor"]) for r in ends} == {
        (ITEM.owner_uri, "ada", "process:sync")
    }
    alias = alias_row(
        ITEM,
        WRITER,
        alias_address="kb://docs/old-a.md",
        canonical_address="kb://docs/a.md",
        reason=AliasReason.MOVED,
        asserted_at=AT,
        version=10,
    )
    await item_link_rows.insert(ch, "loom.address_aliases", [alias])
    owners = await ch.query_all(
        "SELECT owner_uri, toString(alias_key) AS k, toString(reason) AS r"
        " FROM loom.address_alias_owners"
    )
    assert owners == [{"owner_uri": ITEM.owner_uri, "k": str(alias["alias_key"]), "r": "moved"}]
    await item_link_rows.insert(
        ch,
        "loom.document_facets",
        [item_link_rows.facet("kb://docs/a.md", "owner", "entity:person/ada")],
    )
    items = await ch.query_all("SELECT source_uri, field, value FROM loom.document_facet_items")
    assert items == [
        {"source_uri": "kb://docs/a.md", "field": "owner", "value": "entity:person/ada"}
    ]
    record = derivation_row(
        ITEM,
        WRITER,
        content_sha256="ab" * 32,
        profile_version=0,
        profile_digest="",
        state="pending",
        counts=DerivationCounts(),
        version=10,
    )
    await item_link_rows.insert(ch, "loom.item_derivations", [record])
    [stored] = await ch.query_all("SELECT toString(state) AS s FROM loom.item_derivations")
    assert stored == {"s": "pending"}
