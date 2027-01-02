"""The entity suggestion pass stores one row per pair for every admin of a namespace, so
it reads the mentions and co-mentions of the items every reader of the namespace reads:
those stored under the namespace's own name that carry no label set and no removal
entry, less the copies a read of the namespace withholds now. A removal in force now can
lapse later, so an item that carries one feeds no pair even while every reader reads it.
The statements run on clickhouse-local over the production link tables; the pass runs
over them with its other stores in memory."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.knowledge.app import copy_freshness, entity_link_reads
from server.knowledge.domain.addresses import key
from server.knowledge.domain.assigned_source import assigned_uri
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


def _window(forms: list[entity_link_reads.MentionForm]) -> list[tuple[str, int]]:
    """The addresses and versions of a window, by address, once it is checked to come in
    position order."""
    assert [(f.version, f.hash) for f in forms] == sorted((f.version, f.hash) for f in forms)
    return sorted((f.address, f.version) for f in forms)


async def _links(tmp_path: Path, rows: list[dict[str, Any]], *setup: str) -> Any:
    ch = item_link_rows.kept(tmp_path, *setup)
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
        ORG, "eng", (0, 0), upto=UPTO, limit=100, ch=ch
    )
    # The newest version of the later item carries a removal: its older plain version
    # gives no address its version either.
    assert _window(forms) == [(BILLING, 1), (NAMED, 1)]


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
        ORG, "eng", (0, 0), upto=UPTO, limit=100, ch=ch
    )
    assert _window(forms) == [(BILLING, 2), (NAMED, 2), (HIDDEN_NAME, 3)]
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


SOURCE_ID = "0f0e0d0c-0b0a-4908-8706-050403020100"
COPY = assigned_uri(SOURCE_ID, "page-1")
NATIVE = "kb://wiki/native.md"
WITHHELD_NAME = "entity:service/archive api"
# A worker's source past its bound, and a native source withheld: no reader is served
# their copies now.
HELD = copy_freshness.Withheld(
    pairs=frozenset({("eng", SOURCE_ID)}), org=ORG, tagged=frozenset({("eng", "source:wiki")})
)


async def _withholding(tmp_path: Path) -> Any:
    """A plain item, a worker's copy and a native source's document, each mentioning both
    ends; the two copies also mention a name no other item does."""
    ch = await _links(
        tmp_path,
        [
            *_mentions("kb://docs/plain.md", BILLING, NAMED),
            *_mentions(COPY, BILLING, NAMED, WITHHELD_NAME),
            *_mentions(NATIVE, BILLING, NAMED, WITHHELD_NAME),
        ],
        clickhouse_local.ddl("documents"),
    )
    document = {"org": ORG, "namespace": "eng", "content": "", "version": 1}
    await insert(
        ch,
        "loom.documents",
        [
            {**document, "source_uri": NATIVE, "tags": ["source:wiki"]},
            {**document, "source_uri": "kb://docs/plain.md", "tags": ["source:docs"]},
        ],
    )
    return ch


async def test_the_link_reads_leave_out_the_copies_a_read_of_the_namespace_withholds(
    tmp_path: Path,
) -> None:
    ch = await _withholding(tmp_path)
    forms = await entity_link_reads.mention_forms_since(
        ORG, "eng", (0, 0), upto=UPTO, limit=100, exclude=HELD.sql, ch=ch
    )
    assert _window(forms) == [(BILLING, 1), (NAMED, 1)]
    counts = await entity_link_reads.co_mentions_many(
        ORG, "eng", [([key(ORG, BILLING)], [key(ORG, NAMED)])], exclude=HELD.sql, ch=ch
    )
    assert counts == [1]
    # with nothing withheld, the statements are those of a namespace with no withhold
    forms = await entity_link_reads.mention_forms_since(
        ORG, "eng", (0, 0), upto=UPTO, limit=100, ch=ch
    )
    assert _window(forms) == [(WITHHELD_NAME, 1), (BILLING, 1), (NAMED, 1)]


# Fails when the pass opens a suggestion from a name only withheld copies mention, or
# counts them in a pair's co-mentions: no reader of the namespace is served them now.
async def test_a_pass_reads_no_mention_of_a_copy_withheld_from_every_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(monkeypatch)
    world.records += [_record("billing", "Billing API"), _record("archive", "Archive API")]
    monkeypatch.setattr(entity_link_reads, "mention_forms_since", FORMS)
    monkeypatch.setattr(entity_link_reads, "co_mentions_many", CO_MENTIONS)
    asked: list[list[str]] = []

    async def withheld(org: str, namespaces: list[str], **_: Any) -> copy_freshness.Withheld:
        asked.append(list(namespaces))
        return HELD

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    ch = await _withholding(tmp_path)

    await sp.namespace_pass(ch, ORG, "eng")

    opened = {ends: row.co_mentions for ends, row in world.suggestions().items()}
    assert opened == {(BILLING, NAMED): 1}
    assert asked == [["eng"]]


# Fails when a pass that could not learn what a read of the namespace withholds plans its
# window: it would read every copy, or move its watermark past mentions it left out.
async def test_a_pass_that_cannot_read_the_withhold_state_plans_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(monkeypatch)
    world.records += [_record("billing", "Billing API"), _record("archive", "Archive API")]
    monkeypatch.setattr(entity_link_reads, "mention_forms_since", FORMS)
    monkeypatch.setattr(entity_link_reads, "co_mentions_many", CO_MENTIONS)

    async def unread(org: str, namespaces: list[str], **_: Any) -> copy_freshness.Withheld:
        return copy_freshness.Withheld(unread=frozenset(namespaces))

    monkeypatch.setattr(copy_freshness, "withheld", unread)
    ch = await _withholding(tmp_path)

    with pytest.raises(copy_freshness.StampsUnread):
        await sp.namespace_pass(ch, ORG, "eng")
    assert world.versions == [] and world.marks_written == []
