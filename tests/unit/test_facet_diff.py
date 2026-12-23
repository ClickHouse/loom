"""`facets.facet_diff`: an item's live facet rows replaced by the wanted values. A defect
these fail on: an unchanged item writing at a new revision, a changed payload or a
pending record written at a version that does not pass the live row's, a tombstone
sent again, a tombstone that takes the remover's identity instead of the owner's, a
value listed twice written twice, and a value a later build's rule wrote tombstoned by a
build that does not read that rule."""

from __future__ import annotations

from datetime import datetime

from server.knowledge.domain.facets import (
    FacetDiff,
    FacetKey,
    FacetValue,
    LiveFacet,
    explain_text,
    facet_diff,
    parse,
)
from server.knowledge.domain.item_links import EPOCH, ItemRef, Writer

NOW = datetime(2026, 12, 1, 12, 0)
NOW_NS = 1_800_000_000_000_000_000
ITEM = ItemRef("acme", "eng", "https://tracker.example.com/acme/41", 2, "tickets")
SYNC = Writer(actor="sync", source_class="derived", agent="sync")
ADA = Writer(actor="ada@example.com", source_class="user", user_id="ada@example.com")


def value(field: str, raw: str, value_type: str = "keyword", rule_id: str = "r") -> FacetValue:
    v = parse(value_type, raw)
    assert isinstance(v, FacetValue)
    return FacetValue(
        field, v.value, v.type, v.number, v.time, v.version, rule_id, {"input": "metadata.x"}
    )


def live(v: FacetValue, *, version: int = 5, removed: int = 0, writer: Writer = SYNC) -> LiveFacet:
    return LiveFacet(
        field=v.field,
        value=v.value,
        value_type=v.type,
        value_number=v.number,
        value_time=v.time or EPOCH,
        value_version=v.version,
        source_name=ITEM.source_name,
        rule_id=v.rule_id,
        revision=1,
        explain=explain_text(v.explain),
        removed=removed,
        removed_at=EPOCH,
        agent=writer.agent,
        user_id=writer.user_id,
        session_id=writer.session_id,
        actor=writer.actor,
        source_class=writer.source_class,
        version=version,
    )


def diff(
    rows: list[LiveFacet],
    wanted: list[FacetValue],
    *,
    rewrite: bool = False,
    writer: Writer = SYNC,
    unread: frozenset[str] = frozenset(),
) -> FacetDiff:
    held = {r.key: r for r in rows}
    return facet_diff(
        held,
        wanted,
        item=ITEM,
        writer=writer,
        rewrite=rewrite,
        now=NOW,
        now_ns=NOW_NS,
        unread=unread,
    )


def test_an_unchanged_item_writes_nothing_at_any_revision() -> None:
    vs = [value("team", "Billing"), value("due", "2026-12-01", "datetime")]
    got = diff([live(v) for v in vs], vs)
    assert not got.writes


def test_a_new_value_is_inserted_at_now() -> None:
    v = value("team", "Billing")
    got = diff([], [v, v])
    assert [(w.value, w.version) for w in got.inserts] == [(v, NOW_NS)]
    assert got.tombstones == ()


def test_a_changed_payload_or_a_pending_record_writes_past_the_live_version() -> None:
    v = value("team", "Billing")
    ahead = NOW_NS + 10  # a live row from a replica whose clock runs ahead
    moved = FacetValue(v.field, v.value, v.type, rule_id="other", explain=v.explain)
    (w,) = diff([live(v, version=ahead)], [moved]).inserts
    assert w.version == ahead + 1
    (w,) = diff([live(v)], [v], rewrite=True).inserts
    assert w.version == NOW_NS
    (w,) = diff([live(v, removed=1)], [v]).inserts  # a value back after its tombstone
    assert w.value == v


def test_a_value_no_longer_wanted_is_tombstoned_once_with_its_owners_identity() -> None:
    gone, kept = value("team", "Search"), value("team", "Billing")
    rows = [live(gone, version=NOW_NS + 3), live(kept)]
    got = diff(rows, [kept], writer=ADA)
    (t,) = got.tombstones
    assert t.key == FacetKey("team", "Search")
    assert (t.removed, t.removed_at, t.actor, t.version) == (1, NOW, ADA.actor, NOW_NS + 4)
    assert (t.agent, t.user_id, t.source_class) == (SYNC.agent, SYNC.user_id, "derived")
    # the writer's identity is part of the payload: the kept value is now ADA's
    assert [w.value for w in got.inserts] == [kept]


def test_a_value_wanted_again_passes_a_tombstone_from_a_clock_ahead() -> None:
    v = value("team", "Billing")
    (w,) = diff([live(v, version=NOW_NS + 1, removed=1)], [v]).inserts
    assert w.version == NOW_NS + 2


def test_a_tombstone_is_not_sent_again() -> None:
    gone = value("team", "Search")
    assert not diff([live(gone, removed=1)], []).writes


def test_a_value_a_later_builds_rule_wrote_is_kept() -> None:
    later = value("risk", "high", rule_id="later")
    own = value("team", "Billing")
    got = diff([live(later), live(own)], [], unread=frozenset({"later"}))
    assert [t.key for t in got.tombstones] == [FacetKey("team", "Billing")]
    # wanted again by a rule this build reads, the value is its own
    (w,) = diff([live(later)], [value("risk", "high")], unread=frozenset({"later"})).inserts
    assert w.value.rule_id == "r"
