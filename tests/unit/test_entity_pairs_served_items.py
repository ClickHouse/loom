"""The entity suggestion pass stores one row per pair for every admin of a namespace, so
it reads the mentions and co-mentions of the items every reader of the namespace reads:
those stored under the namespace's own name that carry no label set and no removal
entry. A removal in force now can lapse later, so an item that carries one feeds no pair
even while every reader reads it. The statements run on clickhouse-local over the
production link tables; the pass runs over them with its other stores in memory."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app import entity_link_reads
from server.knowledge.domain.addresses import key
from server.memory.app import entity_suggest_pass as sp
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.item_link_rows import ORG, insert
from tests.unit.test_entity_resolution_worker import World, _record

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

BILLING = "entity:service/billing"
NAMED = "entity:service/billing api"
HIDDEN_NAME = "entity:service/payroll api"
SET_NAME = "entity:service/ledger api"
REMOVAL = ("ops#1:everyone",)
UPTO = 10**18
# the link reads themselves, before a world's fakes replace them
FORMS, CO_MENTIONS = entity_link_reads.mention_forms_since, entity_link_reads.co_mentions_many


def _mentions(owner: str, *to: str, **kw: Any) -> list[dict[str, Any]]:
    return [item_link_rows.link(owner, t, ns=kw.pop("ns", "eng"), **kw) for t in to]


async def _links(tmp_path: Path, rows: list[dict[str, Any]]) -> Any:
    ch = item_link_rows.kept(tmp_path)
    await insert(ch, "loom.item_links", rows)
    return ch


def _mixed() -> list[dict[str, Any]]:
    """A plain item, an item that carries a removal entry, a labelled item in the derived
    shadow, a row of a label set under the namespace itself, which no write stores there
    and the read still leaves out, and an item whose newest version took a removal, each
    mentioning both ends."""
    return [
        *_mentions("kb://docs/plain.md", BILLING, NAMED),
        *_mentions("kb://docs/removed.md", BILLING, NAMED, HIDDEN_NAME, reach_removed=REMOVAL),
        *_mentions("kb://docs/labelled.md", BILLING, NAMED, ns="eng~derived", label_set_id=7),
        *_mentions("kb://docs/set.md", BILLING, NAMED, SET_NAME, label_set_id=7),
        *_mentions("kb://docs/later.md", BILLING, NAMED, version=1),
        *_mentions("kb://docs/later.md", BILLING, NAMED, version=2, reach_removed=REMOVAL),
    ]


async def test_the_pass_reads_no_mention_of_an_item_a_removal_or_label_may_hide(
    tmp_path: Path,
) -> None:
    ch = await _links(tmp_path, _mixed())
    forms = await entity_link_reads.mention_forms_since(
        ORG, "eng", (0, ""), upto=UPTO, limit=100, ch=ch
    )
    # The newest version of the later item carries a removal: its older plain version
    # gives no address its version either.
    assert [(f.address, f.version) for f in forms] == [(BILLING, 1), (NAMED, 1)]


async def test_co_mentions_count_only_the_items_every_reader_of_the_namespace_reads(
    tmp_path: Path,
) -> None:
    ch = await _links(tmp_path, _mixed())
    counts = await entity_link_reads.co_mentions_many(
        ORG, "eng", [([key(ORG, BILLING)], [key(ORG, NAMED)])], ch=ch
    )
    assert counts == [1]


async def test_a_namespace_of_plain_items_reads_every_mention_and_co_mention(
    tmp_path: Path,
) -> None:
    ch = await _links(
        tmp_path,
        [
            *_mentions("kb://docs/a.md", BILLING, NAMED),
            *_mentions("kb://docs/b.md", BILLING, NAMED, version=2),
            *_mentions("kb://docs/c.md", HIDDEN_NAME, version=3),
        ],
    )
    forms = await entity_link_reads.mention_forms_since(
        ORG, "eng", (0, ""), upto=UPTO, limit=100, ch=ch
    )
    assert [(f.address, f.version) for f in forms] == [(BILLING, 2), (NAMED, 2), (HIDDEN_NAME, 3)]
    counts = await entity_link_reads.co_mentions_many(
        ORG,
        "eng",
        [([key(ORG, BILLING)], [key(ORG, NAMED)]), ([key(ORG, BILLING)], [key(ORG, HIDDEN_NAME)])],
        ch=ch,
    )
    assert counts == [2, 0]


async def test_a_pass_opens_no_suggestion_from_a_mention_only_a_hidden_item_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name a removal-carrying item alone mentions opens no suggestion, and the pair
    a plain item also mentions counts that item alone."""
    world = World(monkeypatch)
    world.records += [_record("billing", "Billing API"), _record("payroll", "Payroll API")]
    monkeypatch.setattr(entity_link_reads, "mention_forms_since", FORMS)
    monkeypatch.setattr(entity_link_reads, "co_mentions_many", CO_MENTIONS)
    ch = await _links(tmp_path, _mixed())

    await sp.namespace_pass(ch, ORG, "eng")

    opened = {ends: row.co_mentions for ends, row in world.suggestions().items()}
    assert opened == {(BILLING, NAMED): 1}
