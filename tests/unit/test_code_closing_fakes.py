"""The fake ledger answers the closing catch-up's reads over its rows as the store does,
and its link writer records each owner a batch writes unless it fails."""

from __future__ import annotations

import pytest

from server.code.domain import pr_links
from server.code.domain.pr_lexemes import BODY_EXCERPT_CHARS
from server.code.store.index.pr_history import PrVersion
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.app.item_links_read import Derivation
from server.knowledge.app.item_links_write import Asserted
from server.knowledge.domain.item_links import ItemRef
from server.knowledge.domain.source_profile import digest_text
from tests.unit.code_closing_fakes import NS, ORG, REPO, World, ledger_row, totals
from tests.unit.code_closing_fakes import world as world  # the fixture


def _owned(n: int, revision: int) -> Asserted:
    owner = pr_links.owner_of(pr_links.change_address(REPO, n))
    return Asserted(ItemRef(ORG, NS, owner, revision, pr_links.CODE_SOURCE_KEY), [])


async def test_the_ledger_reads_answer_over_the_rows(world: World) -> None:
    """A live row whose excerpt holds BODY_EXCERPT_CHARS bytes is cut, as the store reads
    the excerpt's length; a short one, and a tombstoned one, is not."""
    cut = "x" * BODY_EXCERPT_CHARS
    world.rows = {2: ledger_row(2, cut), 1: ledger_row(1)}
    world.rows[3] = ledger_row(3, cut, tombstoned=True)
    world.rows[4] = ledger_row(4, "é" * (BODY_EXCERPT_CHARS // 2))
    assert await world.pr_history_generation(ORG, NS) == (4, 410)
    assert await world.pr_versions(ORG, NS) == [
        PrVersion(1, 101, False),
        PrVersion(2, 102, True),
        PrVersion(3, 103, False),
        PrVersion(4, 104, True),
    ]
    assert await world.bodies_for(ORG, NS, [2, 9]) == {2: world.rows[2]}
    assert world.reads == ["generation", "versions", ("bodies", [2, 9])]


async def test_a_batch_records_each_owner_unless_it_fails(world: World) -> None:
    digests = {pr_links.CLOSING_CLASS: "0123456789abcdef"}
    await item_links_write.assert_batch(
        [_owned(1, 101)], writer=None, asserters=(), record_digests=digests
    )
    prefix = pr_links.change_prefix(REPO)
    held = await item_links_read.derivations(ORG, NS, prefix)
    assert held == {prefix + "1": Derivation(101, digest_text(digests), "current")}
    at = (digest_text(digests), "closing=0f")
    counted = await item_links_read.derivation_totals(ORG, NS, prefix, at)
    assert counted == (1, 101) == totals(held, at)
    assert await item_links_read.derivation_totals(ORG, NS, prefix, ("closing=0f",)) == (0, 0)
    world.fail = True
    with pytest.raises(ConnectionError):
        await item_links_write.assert_batch(
            [_owned(2, 102)], writer=None, asserters=(), record_digests=digests
        )
    assert world.derived() == [[1], [2]] and len(world.records) == 1
