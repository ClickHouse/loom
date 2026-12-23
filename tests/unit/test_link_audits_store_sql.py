"""The audit store's statements on clickhouse-local over the production tables: a draw's
key-range arms over `item_links`, the sample ids it hashes, and the samples, labels and
counts of `link_audit_labels`.

A defect these fail on: an arm that reads another asserter, a retracted link or one
drawn already, an arm that does not stop at its limit, arms answered out of the starts'
order, a sample id that is not the
16-digit hash of the link's key (or loses its leading zeros), a label that a sample drawn
again replaces, and counts read across extractor versions or from unlabelled samples."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.item_links import Authority, Basis, ItemRef, LinkAssertion
from server.knowledge.store import link_audits as store
from server.knowledge.store.item_links import link_row
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.item_link_rows import AT, ORG, insert, writer

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

NS = "eng"
X = "extractor:tickets/ticket_refs@2"
OWNERS = [f"https://tracker.example.com/OPS/{i}" for i in (1, 2, 3)]


def link(
    owner: str, to: str, *, asserter: str = X, removed: bool = False, version: int = 1
) -> dict[str, Any]:
    a = LinkAssertion("references", owner, to, Basis.STATED, Authority.STRONG, asserter)
    return link_row(
        ItemRef(ORG, NS, owner, 1), a, writer("sync"), asserted_at=AT, version=version,
        removed_at=AT if removed else None,
    )  # fmt: skip


async def test_a_draw_reads_each_start_on_in_key_order_past_the_drawn(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    t = "https://tracker.example.com/OPS/{}"
    await insert(
        ch,
        "loom.item_links",
        [
            link(OWNERS[0], t.format(70)),
            link(OWNERS[0], t.format(71)),
            link(OWNERS[1], t.format(72)),
            link(OWNERS[1], t.format(73), asserter="field:parent"),
            link(OWNERS[2], t.format(74)),
            link(OWNERS[2], t.format(75), removed=True, version=2),
            link(OWNERS[2], t.format(75)),
        ],
    )

    every = await store.candidates(ORG, NS, X, [OWNERS[0]], [], per=10, ch=ch)
    assert {(r["owner_uri"], r["to_address"]) for r in every} == {
        (OWNERS[0], t.format(70)),
        (OWNERS[0], t.format(71)),
        (OWNERS[1], t.format(72)),
        (OWNERS[2], t.format(74)),
    }
    assert [r["owner_uri"] for r in every] == sorted(r["owner_uri"] for r in every)
    assert {r["owner_uri"] for r in every} == set(OWNERS)
    assert all(re.fullmatch(r"[0-9a-f]{16}", r["sample_id"]) for r in every)
    assert len({r["sample_id"] for r in every}) == 4

    # One arm a start, each stopping at its limit, answered in the starts' order; a drawn
    # link is skipped.
    first = every[0]["sample_id"]
    for _ in range(5):
        arms = await store.candidates(ORG, NS, X, [OWNERS[2], OWNERS[0]], [first], per=1, ch=ch)
        assert [r["owner_uri"] for r in arms] == [OWNERS[2], OWNERS[0]]
        assert [r["to_address"] for r in arms] == [t.format(74), t.format(71)]
    again = await store.candidates(ORG, NS, X, [OWNERS[0]], [], per=10, ch=ch)
    assert [r["sample_id"] for r in again] == [r["sample_id"] for r in every]


def test_a_sample_id_keeps_its_leading_zeros() -> None:
    """`hex` drops a hash's leading zero bytes; the id is padded back to 16 digits."""
    values = (
        "SELECT 'eng' AS namespace, 'o' AS owner_uri, 'x' AS asserter, 'r' AS relation, "
        "toUInt64(1) AS to_key, toUInt64(2) AS from_key"
    )
    [row] = clickhouse_local.run(
        [],
        f"SELECT {store.SAMPLE_ID_SQL} AS id, "
        "lower(hex(cityHash64(namespace, owner_uri, asserter, relation, to_key, from_key))) AS raw, "
        "leftPad(lower(hex(toUInt64(255))), 16, '0') AS small "
        f"FROM ({values})",
    )
    assert re.fullmatch(r"[0-9a-f]{16}", row["id"]) and row["id"].endswith(row["raw"])
    assert row["small"] == "00000000000000ff"


def sample(sample_id: str, *, version: int = 2, owner: str = OWNERS[0]) -> dict[str, Any]:
    return store.sample_row(
        org=ORG,
        namespace=NS,
        source="tickets",
        extractor="ticket_refs",
        version=version,
        owner_namespace=NS,
        link={
            "sample_id": sample_id,
            "owner_uri": owner,
            "asserted_revision": 4,
            "relation": "references",
            "from_address": owner,
            "to_address": "https://tracker.example.com/OPS/70",
        },
        span=(3, 8),
        actor="process:sync",
    )


async def test_a_label_outlives_a_sample_drawn_again(tmp_path: Path) -> None:
    ch = item_link_rows.kept(tmp_path)
    audit = (ORG, NS, "tickets", "ticket_refs", 2)
    await store.insert_samples([sample("00000000000000a1"), sample("00000000000000a2")], ch=ch)
    await store.insert_samples([sample("00000000000000a9", version=1)], ch=ch)
    row = await store.sample(*audit, "00000000000000a1", ch=ch)
    assert row is not None and row["label"] == "unlabelled" and row["span_end"] == 8
    labelled = store.label_row(
        row,
        "correct",
        agent="-",
        user_id="ops@acme.com",
        session_id="-",
        actor="human:ops@acme.com",
    )
    await store.insert_label(labelled, ch=ch)
    # A concurrent call draws the same link again.
    await store.insert_samples([sample("00000000000000a1")], ch=ch)

    rows = await store.samples(*audit, ch=ch)
    assert [(r["sample_id"], r["label"]) for r in rows] == [
        ("00000000000000a1", "correct"),
        ("00000000000000a2", "unlabelled"),
    ]
    assert rows[0]["user_id"] == "ops@acme.com"
    assert await store.label_counts(*audit, ch=ch) == (1, 0, 1)
    assert await store.label_counts(ORG, NS, "tickets", "ticket_refs", 1, ch=ch) == (0, 0, 1)
    assert await store.sample(*audit, "0123456789abcdef", ch=ch) is None

    counts = await store.org_label_counts(ORG, ch=ch)
    assert sorted((r["extractor_version"], r["correct"], r["incorrect"]) for r in counts) == [
        (1, 0, 0),
        (2, 1, 0),
    ]
    assert await store.labelled_orgs(ch=ch) == [ORG]
