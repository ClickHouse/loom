"""Observed access's pure rules (server/knowledge/domain/observed.py) and the access word
(server/knowledge/domain/sources.py): which presenter rows count toward a source's
presenters, and who reads an observed source's copies.

A defect these fail on: a stopped row or a state this build does not know counted toward
the cap, a renumbered migration the add's fleet gate would wait on, an access word the
contract does not name, an observed source read by the whole namespace or served with
mirrored sources off, its rule silent on the items held until one presenter opts in or
on a listing its kind's live verdict does not prove complete, and its rows in the mirror
keyed by its name, which a source added again under it would share.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from server.knowledge.domain import observed
from server.knowledge.domain import sources as domain
from server.knowledge.domain.native_proof import NativePersonListing
from server.knowledge.domain.source_contract import ACCESS_WORDS

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


def test_the_gate_constant_names_the_presenter_migration() -> None:
    """Fails when the constant and the file's number differ: the add would wait on
    another file, or store an observed source before every process reads presenters."""
    files = sorted(p.name for p in MIGRATIONS.glob("*_observed_presenters.sql"))
    assert files == [f"{observed.OBSERVED_MIGRATION:03d}_observed_presenters.sql"]
    assert "loom.knowledge_source_presenters" in (MIGRATIONS / files[0]).read_text()


def test_the_access_word_is_one_the_contract_names() -> None:
    assert domain.OBSERVED_ACCESS in ACCESS_WORDS
    assert domain.MIRROR_ACCESS == {domain.MIRRORED_ACCESS, domain.OBSERVED_ACCESS}


def test_only_a_presenting_or_waiting_row_counts_toward_the_presenters() -> None:
    assert observed.joined("presenting") and observed.joined("waiting")
    assert not observed.joined("stopped") and not observed.joined("")
    assert not observed.joined("a-later-state")
    assert observed.JOINED_STATES == {"presenting", "waiting"}


def test_the_notice_says_whose_account_reads_and_who_reads_what_is_stored() -> None:
    for words in ("your account", "under your name", "opt in", "Stop presenting"):
        assert words in observed.NOTICE


def test_a_change_of_the_notice_raises_its_version() -> None:
    """A person's consent row holds the version they read, so a new text under an old
    version records consent to words they never saw. Changing the text: raise
    `NOTICE_VERSION`, then update both values here."""
    digest = hashlib.sha256(observed.NOTICE.encode()).hexdigest()
    assert (observed.NOTICE_VERSION, digest) == (
        2,
        "26cb93d14c364b14fcfb56d9a7d9887180049aeef9d4145f2031d94afdb773e0",
    )


def _observed() -> domain.KnowledgeSource:
    return domain.KnowledgeSource(
        org="acme",
        namespace="support",
        name="team-wiki",
        kind="notion",
        source_id="5d1b7c1e-8f0a-4d63-9a51-0d1f2b3c4d5e",
        access=domain.OBSERVED_ACCESS,
    )


def _rule(*, auth_on: bool = True, mirrors_on: bool = True) -> domain.AccessRule:
    return domain.access_rule(
        _observed(), auth_on=auth_on, mirrors_on=mirrors_on, team_reads_on=True, copies_on=True
    )


def test_an_observed_source_is_read_by_its_listing_presenters() -> None:
    rule = _rule()
    assert (rule.reader_policy, rule.stores_copy) == (domain.POLICY_PRESENTERS_LISTED, True)
    src = _observed()
    assert domain.is_observed(src) and domain.mirror_synced(src)
    # Its copies live in the namespace's mirror, once the source names it.
    assert not domain.has_home(src)
    homed = dataclasses.replace(src, mirror="support.mirror")
    assert domain.has_home(homed) and domain.home(homed)[0] == "support.mirror"


@pytest.mark.parametrize(
    ("verdict", "limits"),
    [
        (None, (domain.LIMIT_ENUMERATION_INCOMPLETE, domain.LIMIT_SINGLE_PRESENTER_ITEMS_HELD)),
        (
            NativePersonListing(proven=True, reason="", enumeration_complete=False),
            (domain.LIMIT_ENUMERATION_INCOMPLETE, domain.LIMIT_SINGLE_PRESENTER_ITEMS_HELD),
        ),
        (
            NativePersonListing(proven=True, reason="", enumeration_complete=True),
            (domain.LIMIT_SINGLE_PRESENTER_ITEMS_HELD,),
        ),
    ],
    ids=["no_verdict", "incomplete", "complete"],
)
def test_an_observed_rule_states_its_limits(
    monkeypatch: pytest.MonkeyPatch, verdict: NativePersonListing | None, limits: tuple[str, ...]
) -> None:
    kinds = {} if verdict is None else {"notion": verdict}
    monkeypatch.setattr(domain, "NATIVE_PERSON_LISTING", MappingProxyType(kinds))
    assert _rule().limits == limits
    assert _rule(mirrors_on=False).limits == ()


def test_an_observed_source_is_read_by_nobody_with_mirrored_sources_off_or_no_sign_in() -> None:
    off = _rule(mirrors_on=False)
    assert (off.reader_policy, off.reason) == (
        domain.POLICY_UNAVAILABLE,
        domain.REASON_MIRRORED_SOURCES_OFF,
    )
    assert _rule(auth_on=False).reason == domain.REASON_AUTH_OFF


def test_an_observed_sources_rows_in_the_mirror_are_keyed_by_its_id() -> None:
    """Its copies, their derivation records, its re-derivation rows and its turn backfill's
    row live in the mirror under its id, as a mirrored source's do."""
    src = dataclasses.replace(_observed(), mirror="support.mirror")
    sid = src.source_id
    assert domain.copy_tag(src) == domain.source_id_tag(sid)
    assert domain.stored_uri(src, "kb://wiki/page") == domain.mirror_uri("kb://wiki/page", sid)
    assert domain.item_derive_keys(src) == (
        domain.DERIVE_KEY_PREFIX + sid,
        domain.DERIVE_CONTROL_PREFIX + sid,
    )
    assert domain.backfill_state_at(src) == ("support.mirror", domain.BACKFILL_KEY_PREFIX + sid)


# -- the listing --------------------------------------------------------------------

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)


@dataclasses.dataclass
class _Row:
    state: str = "presenting"
    complete_pass: str = "p1"
    last_complete_listing_at: datetime = NOW - timedelta(minutes=30)


def test_the_listing_gate_names_its_migration() -> None:
    """Fails when the constant and the file's number differ."""
    files = sorted(p.name for p in MIGRATIONS.glob("*_observed_listing.sql"))
    assert files == [f"{observed.LISTING_MIGRATION:03d}_observed_listing.sql"]
    text = (MIGRATIONS / files[0]).read_text()
    assert "loom.knowledge_presenter_listing" in text and "loom.knowledge_presenter_sets" in text


def test_no_listing_a_presenter_is_judged_by_expires() -> None:
    """Fails when the listing rows' TTL is less than twice the most a pass trusts a
    listing for, so a raised setting would judge presenters by listings already gone."""
    text = (MIGRATIONS / f"{observed.LISTING_MIGRATION:03d}_observed_listing.sql").read_text()
    [ttl] = re.findall(r"TTL toDateTime\(listed_at\) \+ INTERVAL (\d+) SECOND", text)
    assert int(ttl) == 2 * observed.LISTING_BOUND_MAX_S


def test_a_presenter_set_has_one_id_whatever_the_order_of_its_members() -> None:
    """Fails when two listings of the same people intern two sets, or two sets share one."""
    one = observed.presenter_set_id(["b@example.com", "a@example.com", "b@example.com"])
    assert one == observed.presenter_set_id(["a@example.com", "b@example.com"])
    assert len(one) == observed.SET_ID_CHARS and int(one, 16) >= 0
    assert one != observed.presenter_set_id(["a@example.com"])


def test_a_presenter_admits_only_while_presenting_with_a_fresh_complete_listing() -> None:
    """Fails when a waiting or stopped presenter, one with no complete listing, one past
    the bound, one past LISTING_BOUND_MAX_S under a longer bound or one on a future clock
    admits."""
    assert observed.fresh(_Row(), 3600, NOW)
    assert not observed.fresh(_Row(state="waiting"), 3600, NOW)
    assert not observed.fresh(_Row(state="stopped"), 3600, NOW)
    assert not observed.fresh(_Row(complete_pass=""), 3600, NOW)
    assert not observed.fresh(_Row(last_complete_listing_at=NOW - timedelta(hours=2)), 3600, NOW)
    assert not observed.fresh(_Row(last_complete_listing_at=NOW + timedelta(minutes=1)), 3600, NOW)
    week = observed.LISTING_BOUND_MAX_S
    aged = _Row(last_complete_listing_at=NOW - timedelta(seconds=week + 60))
    assert not observed.fresh(aged, 2 * week, NOW)


def test_an_item_one_person_opens_is_held_back_unless_they_opted_in() -> None:
    """Fails when an item only one presenter lists is stored without their opt-in, or one
    the kind reports private is stored because two people list it."""
    nobody = lambda _p: False  # noqa: E731
    everyone = lambda _p: True  # noqa: E731
    assert observed.held_back(["a"], None, nobody)
    assert not observed.held_back(["a"], None, everyone)
    assert not observed.held_back(["a", "b"], None, nobody)
    assert observed.held_back(["a", "b"], True, nobody)
    assert not observed.held_back(["a"], False, nobody)


def test_the_cadence_a_rate_meets_grows_with_presenters_and_requests() -> None:
    """Fails when a listing takes no request, the cadence ignores how many listings share
    the rate, or a cadence below the floor is offered."""
    assert observed.listing_requests(0, 100) == 1
    assert observed.listing_requests(250, 100) == 3
    floor = 900
    whole: dict[str, Any] = {"rate_rps": 3, "share": 1.0}
    small = observed.smallest_cadence_s(presenters=1, requests=1, floor_s=floor, **whole)
    assert small == floor
    assert observed.smallest_cadence_s(presenters=1, requests=0, floor_s=0, **whole) == 60
    # 2,000 presenters of 100 requests a listing each, four at once, 3 a second: 16,667 s,
    # rounded up to the minute.
    many = observed.smallest_cadence_s(presenters=2000, requests=100, floor_s=floor, **whole)
    assert many == 16_680
    assert observed.requests_per_day(presenters=10, requests=3, cadence_s=1800) == 1440


def test_the_cadence_counts_only_the_share_of_it_listings_start_in() -> None:
    """Fails when listings are taken to run through the whole cadence while they start in
    only a share of each interval: a source would admit presenters it cannot list."""
    kw: dict[str, Any] = {"requests": 100, "rate_rps": 3, "floor_s": 0}
    # 18 presenters of 100 requests, four at once at 3 a second: 150 s of listing, which a
    # sixth of each cadence holds at 900 s and not below.
    assert observed.smallest_cadence_s(presenters=18, share=1 / 6, **kw) == 900
    assert observed.smallest_cadence_s(presenters=19, share=1 / 6, **kw) == 960
    assert observed.smallest_cadence_s(presenters=18, share=1.0, **kw) == 180
    # The edge: 18 fit a 900 s cadence at that share, the 19th waits.
    assert observed.admitted(presenting=10, waiting=20, cadence_s=900, share=1 / 6, **kw) == 8


def test_waiting_presenters_are_admitted_while_the_cadence_still_holds() -> None:
    """Fails when a waiting presenter is admitted past what the rate lists at the cadence,
    or one that fits is kept waiting."""
    kw: dict[str, Any] = {"requests": 100, "rate_rps": 3, "floor_s": 900, "share": 1.0}
    # One listing of 100 requests at 4 at once, 3 a second: 108 presenters fit 900 s.
    assert observed.admitted(presenting=100, waiting=20, cadence_s=900, **kw) == 8
    assert observed.admitted(presenting=108, waiting=5, cadence_s=900, **kw) == 0
    assert observed.admitted(presenting=0, waiting=0, cadence_s=900, **kw) == 0
