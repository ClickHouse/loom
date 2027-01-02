"""The entity suggestion pass checks its open suggestions again, a page each window, from a
position it keeps in its watermark: each count is taken again from the items every reader
of the namespace reads now, and a suggestion whose mention no such item names any more is
deleted, every version of it. So a suggestion an earlier build opened from an item that
carries a removal entry, and a count that took in an item given one since, are served for
at most one lap of the open suggestions. A suggestion a decision holds is left, and so is
one whose mention only a copy withheld for now names, counted without it. The page read
runs on clickhouse-local over the production table; the pass runs over the link tables
there, its other stores in memory."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from server.core import governance_journal
from server.core.governance_journal import GovernanceBypass
from server.knowledge.app import copy_freshness, entity_link_reads
from server.memory.app import entity_suggest_pass as sp
from server.memory.domain.entity_kinds import pair_ends
from server.memory.domain.entity_suggest import ACTOR, PairEvidence
from server.memory.store import entity_pairs as pairs_store
from server.memory.store import entity_records as records_store
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import KeptCH, ddl
from tests.unit.item_link_rows import ORG, insert
from tests.unit.test_entity_pairs_served_items import HELD, WITHHELD_NAME, _withholding
from tests.unit.test_entity_resolution_worker import T0, World, _record, position_hash

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

BILLING = "entity:service/billing"
BILLING_V2 = "entity:service/billing-v2"
PAYROLL = "entity:service/payroll"
NAMED = "entity:service/billing api"  # a plain item and a removal-carrying one name it
HIDDEN = "entity:service/payroll api"  # a removal-carrying item alone names it
DECIDED = "entity:service/payroll app"  # the same, on a pair a decision holds
UNNAMED = "entity:service/ledger api"  # no item names it, withheld or served
REMOVAL = ("ops#1:everyone",)
# past every record the world holds, so a window plans none of them
PAST_RECORDS = pairs_store.Watermark((0, 0), (10**18, "", 0))
CO_MENTIONS = entity_link_reads.co_mentions_many


def _mentions(owner: str, *to: str, **kw: Any) -> list[dict[str, Any]]:
    return [item_link_rows.link(owner, t, ns="eng", **kw) for t in to]


def _stored(
    world: World, left: str, right: str, co_mentions: int, *, pair_kind: str = "mention_record"
) -> None:
    """An open suggestion as an earlier build wrote it."""
    a, b = pair_ends(left, right)
    e = PairEvidence("service", a, b, pair_kind, 0.8)  # type: ignore[arg-type]
    world.versions.append(
        pairs_store.pair_row(
            ORG,
            "eng",
            e,
            co_mentions=co_mentions,
            opened_at=T0,
            version=1_000,
            actor=ACTOR,
            source_class="derived",
        )
    )


def _decided(world: World, left: str, right: str) -> None:
    a, b = pair_ends(left, right)
    world.versions.append(
        pairs_store.decision_row(
            ORG,
            "eng",
            kind="service",
            left=a,
            right=b,
            decision_id="00000000-0000-4000-8000-000000000001",
            pair_kind="mention_record",
            decision="same",
            keep=b,
            reason="one service",
            actor="ana@example.com",
            source_class="human",
            person_keys=(),
            decided_at=T0,
            version=2_000,
        )
    )


async def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[World, Any]:
    world = World(monkeypatch)
    world.records += [
        _record("billing", "Billing"),
        _record("billing-v2", "Billing v2"),
        _record("payroll", "Payroll"),
    ]
    world.marks["eng"] = PAST_RECORDS
    monkeypatch.setattr(entity_link_reads, "co_mentions_many", CO_MENTIONS)
    ch = item_link_rows.kept(tmp_path)
    await insert(
        ch,
        "loom.item_links",
        [
            *_mentions("kb://docs/plain.md", BILLING, NAMED),
            *_mentions(
                "kb://docs/removed.md",
                BILLING,
                BILLING_V2,
                NAMED,
                HIDDEN,
                DECIDED,
                PAYROLL,
                reach_removed=REMOVAL,
            ),
        ],
    )
    return world, ch


# Fails when the open suggestions stay as an earlier build wrote them: a suggestion opened
# from a name only a removal-carrying item mentions, and counts that took such an item in,
# served to every admin of the namespace until a decision, the cap or a new plan.
async def test_a_pass_checks_its_open_suggestions_against_the_items_every_reader_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, ch = await _world(tmp_path, monkeypatch)
    _stored(world, NAMED, BILLING, 2)
    _stored(world, HIDDEN, PAYROLL, 1)
    _stored(world, BILLING, BILLING_V2, 1, pair_kind="record_record")
    _stored(world, DECIDED, PAYROLL, 1)
    _decided(world, DECIDED, PAYROLL)
    held = world.suggestions()[pair_ends(DECIDED, PAYROLL)]

    done = await sp.namespace_pass(ch, ORG, "eng")

    got = world.suggestions()
    assert {ends: (r.state, r.co_mentions) for ends, r in got.items()} == {
        pair_ends(NAMED, BILLING): ("open", 1),
        pair_ends(BILLING, BILLING_V2): ("open", 0),
        pair_ends(DECIDED, PAYROLL): ("open", 1),
    }
    # every version of the suggestion whose mention no such item names is gone
    assert not [v for v in world.versions if HIDDEN in (v["left_address"], v["right_address"])]
    recounted = got[pair_ends(NAMED, BILLING)]
    assert (recounted.opened_at, recounted.name_score) == (T0, 0.8)
    assert recounted.version > 1_000
    assert got[pair_ends(DECIDED, PAYROLL)] == held
    assert (done.recounted, done.unmentioned) == (2, 1)
    # the page came back short: the next window checks from the first again
    assert world.marks["eng"] == PAST_RECORDS
    again = len(world.versions)
    done = await sp.namespace_pass(ch, ORG, "eng")
    assert (done.recounted, done.unmentioned, len(world.versions)) == (0, 0, again)


async def test_the_check_reads_a_page_each_window_and_starts_again_past_the_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, ch = await _world(tmp_path, monkeypatch)
    monkeypatch.setattr(sp, "RECHECK_PAGE", 2)
    _stored(world, NAMED, BILLING, 2)
    _stored(world, BILLING, PAYROLL, 1, pair_kind="record_record")
    _stored(world, BILLING, BILLING_V2, 1, pair_kind="record_record")
    first, second, third = sorted(world.suggestions(), key=lambda e: position_hash(*e))

    assert (await sp.namespace_pass(ch, ORG, "eng")).recounted == 2
    assert world.marks["eng"].recheck == ("service", position_hash(*second))
    assert {e: r.co_mentions for e, r in world.suggestions().items()} == {
        first: 1,
        second: 0,
        third: 1,
    }
    assert (await sp.namespace_pass(ch, ORG, "eng")).recounted == 1
    assert world.marks["eng"].recheck == ("", 0)
    assert {r.co_mentions for r in world.suggestions().values()} == {0, 1}


async def test_the_check_deletes_inside_its_housekeeping_path(
    census_guard: Callable[[Any], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check deletes a suggestion outside `entity.suggestion_recheck`: the
    strict guard over the census raises on it."""
    row = {
        **pairs_store.pair_row(
            ORG,
            "eng",
            PairEvidence("service", PAYROLL, HIDDEN, "mention_record", 0.8),
            co_mentions=1,
            opened_at=T0,
            version=1_000,
            actor=ACTOR,
            source_class="derived",
        ),
        "left_address": PAYROLL,
        "right_address": HIDDEN,
        "pair_hash": 7,
    }
    ch = (
        RecordingCH()
        .on(pairs_store.OPEN_AFTER, [row])
        .on("FROM loom.entity_records", [])
        .on("FROM loom.address_alias_owners FINAL", [])
        .on("FROM loom.item_link_ends FINAL", [])
    )
    census_guard(ch)
    # neither end is a record
    monkeypatch.setattr(records_store, "by_keys", lambda *a, **k: _none())
    nxt, recounted, deleted = await sp._recheck(
        ch,  # type: ignore[arg-type]
        ORG,
        "eng",
        ("", 0),
        None,
        actor=ACTOR,
    )
    assert (nxt, recounted, deleted) == (("", 0), 0, 1)
    [delete] = ch.statements("DELETE FROM", kind="execute")
    assert delete.sql == pairs_store.DELETE_SUGGESTIONS
    with pytest.raises(GovernanceBypass):
        governance_journal.observe_statement(delete.sql)


async def _none() -> list[Any]:
    return []


def _pair(left: str, right: str, **kw: Any) -> dict[str, Any]:
    a, b = pair_ends(left, right)
    e = PairEvidence("service", a, b, "mention_record", 0.8)
    row = pairs_store.pair_row(
        ORG,
        kw.pop("ns", "eng"),
        e,
        co_mentions=1,
        opened_at=T0,
        version=kw.pop("version", 1_000),
        actor=ACTOR,
        source_class="derived",
    )
    return {**row, **kw}


async def test_the_page_read_takes_the_open_suggestions_no_decision_holds_in_hash_order(
    tmp_path: Path,
) -> None:
    kept = KeptCH(tmp_path, ddl("entity_pairs"))
    now = time.time_ns()
    decision = pairs_store.decision_row(
        ORG,
        "eng",
        kind="service",
        left=PAYROLL,
        right=DECIDED,
        decision_id="00000000-0000-4000-8000-000000000001",
        pair_kind="mention_record",
        decision="same",
        keep=PAYROLL,
        reason="one service",
        actor="ana@example.com",
        source_class="human",
        person_keys=(),
        decided_at=T0,
        version=now,
    )
    revoked = {
        **decision,
        "left_address": BILLING,
        "right_address": NAMED,
        "decision_id": "00000000-0000-4000-8000-000000000002",
        "revoked_at": T0,
    }
    await insert(
        kept,
        "loom.entity_pairs",
        [
            _pair(NAMED, BILLING),  # a revoked decision holds it no more
            _pair(HIDDEN, PAYROLL, version=1),
            _pair(HIDDEN, PAYROLL, version=2, state="dropped", reason="over_cap"),
            _pair(DECIDED, PAYROLL),
            _pair(BILLING, BILLING_V2, kind="person"),
            _pair(BILLING, BILLING_V2),
            _pair(BILLING, PAYROLL, ns="ops"),
            _pair(PAYROLL, NAMED, version=1, state="dropped"),
            _pair(PAYROLL, NAMED, version=2),  # open again
            decision,
            revoked,
        ],
    )
    page = await pairs_store.open_after(ORG, "eng", ("", 0), 3, ch=kept)
    rest = await pairs_store.open_after(ORG, "eng", (page[-1][0].kind, page[-1][1]), 3, ch=kept)
    assert len(page) == 3 and len(rest) == 1
    got = [*page, *rest]
    # by kind, then by the hash of the ends, which the store answers as ClickHouse has it
    assert [(r.kind, h) for r, h in got] == sorted((r.kind, h) for r, h in got)
    for r, h in got:
        [row] = await kept.query_all(
            "SELECT cityHash64({l:String}, {r:String}) AS h", {"l": r.left, "r": r.right}
        )
        assert int(row["h"]) == h
    assert sorted((r.kind, r.left, r.right, r.version) for r, _ in got) == [
        ("person", BILLING, BILLING_V2, 1_000),
        ("service", BILLING, NAMED, 1_000),
        ("service", BILLING, BILLING_V2, 1_000),
        ("service", NAMED, PAYROLL, 2),
    ]
    assert all(r.state == "open" and r.co_mentions == 1 for r, _ in got)


def _withheld_world(
    monkeypatch: pytest.MonkeyPatch, withheld: list[copy_freshness.Withheld]
) -> World:
    """A world whose namespace withholds `withheld[0]` when the pass reads it."""
    world = World(monkeypatch)
    world.records.append(_record("billing", "Billing API"))
    world.marks["eng"] = PAST_RECORDS
    monkeypatch.setattr(entity_link_reads, "co_mentions_many", CO_MENTIONS)

    async def now(org: str, namespaces: list[str], **_: Any) -> copy_freshness.Withheld:
        return withheld[0]

    monkeypatch.setattr(copy_freshness, "withheld", now)
    return world


# Fails when the check deletes a suggestion whose mention only copies withheld for now
# name: nothing opens it again once they are served, as the mentions window has passed
# their links.
async def test_a_suggestion_only_a_withheld_copy_names_is_kept_and_counted_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    withheld = [HELD]
    world = _withheld_world(monkeypatch, withheld)
    ch = await _withholding(tmp_path)
    _stored(world, WITHHELD_NAME, BILLING, 2)

    done = await sp.namespace_pass(ch, ORG, "eng")
    row = world.suggestions()[pair_ends(WITHHELD_NAME, BILLING)]
    assert (row.state, row.co_mentions, row.opened_at) == ("open", 0, T0)
    assert (done.recounted, done.unmentioned) == (1, 0)

    withheld[0] = copy_freshness.Withheld()  # both copies are served again
    await sp.namespace_pass(ch, ORG, "eng")
    row = world.suggestions()[pair_ends(WITHHELD_NAME, BILLING)]
    assert (row.state, row.co_mentions, row.opened_at) == ("open", 2, T0)


# Fails when the check keeps every suggestion while any copy is withheld: one whose mention
# no item names at all would be served for as long as the withhold lasts.
async def test_a_suggestion_no_item_names_is_deleted_while_a_copy_is_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _withheld_world(monkeypatch, [HELD])
    ch = await _withholding(tmp_path)
    _stored(world, WITHHELD_NAME, BILLING, 2)
    _stored(world, UNNAMED, BILLING, 1)

    done = await sp.namespace_pass(ch, ORG, "eng")

    got = world.suggestions()
    assert {ends: (r.state, r.co_mentions) for ends, r in got.items()} == {
        pair_ends(WITHHELD_NAME, BILLING): ("open", 0)
    }
    assert not [v for v in world.versions if UNNAMED in (v["left_address"], v["right_address"])]
    assert (done.recounted, done.unmentioned) == (1, 1)
