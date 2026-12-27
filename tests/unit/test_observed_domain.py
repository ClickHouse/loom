"""Observed access's pure rules (server/knowledge/domain/observed.py) and the access word
(server/knowledge/domain/sources.py): a presenter set's id, which presenter admits
anything now, and who reads an observed source's copies.

A defect these fail on: the same people naming two sets, a presenter who stopped, waits,
never listed or whose listing failed or aged past the bound still admitting, a renumbered
migration the add's fleet gate would wait on, an access word the contract does not name,
and an observed source read by the whole namespace or served with mirrored sources off.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from server.knowledge.domain import observed
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_contract import ACCESS_WORDS

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
BOUND = timedelta(hours=6)


def test_the_gate_constant_names_the_presenter_migration() -> None:
    """Fails when the constant and the file's number differ: the add would wait on
    another file, or store an observed source before every process reads presenters."""
    files = sorted(p.name for p in MIGRATIONS.glob("*_observed_presenters.sql"))
    assert files == [f"{observed.OBSERVED_MIGRATION:03d}_observed_presenters.sql"]
    assert "loom.knowledge_source_presenters" in (MIGRATIONS / files[0]).read_text()


def test_the_access_word_is_one_the_contract_names() -> None:
    assert domain.OBSERVED_ACCESS in ACCESS_WORDS
    assert domain.MIRROR_ACCESS == {domain.MIRRORED_ACCESS, domain.OBSERVED_ACCESS}


def test_the_same_people_name_the_same_set() -> None:
    one = observed.presenter_set_id(["bea@example.com", "al@example.com"])
    assert one == observed.presenter_set_id(["al@example.com", "bea@example.com", "al@example.com"])
    assert len(one) == observed.SET_ID_HEX
    assert one != observed.presenter_set_id(["al@example.com"])
    # One per line: two people never name the set of one whose name holds both.
    assert observed.presenter_set_id(["a", "b"]) != observed.presenter_set_id(["a\nb", ""])


@pytest.mark.parametrize(
    ("presenter", "admits"),
    [
        (observed.Presenter("presenting", NOW - timedelta(hours=1)), True),
        (observed.Presenter("presenting", NOW - BOUND), True),
        (observed.Presenter("presenting", NOW - BOUND - timedelta(seconds=1)), False),
        (observed.Presenter("presenting", None), False),
        (observed.Presenter("waiting", NOW - timedelta(hours=1)), False),
        (observed.Presenter("stopped", NOW - timedelta(hours=1)), False),
        (observed.Presenter("unknown-state", NOW - timedelta(hours=1)), False),
        (
            observed.Presenter("presenting", NOW - timedelta(hours=2), NOW - timedelta(hours=1)),
            False,
        ),
        (
            observed.Presenter("presenting", NOW - timedelta(hours=1), NOW - timedelta(hours=2)),
            True,
        ),
    ],
)
def test_a_presenter_admits_only_while_presenting_with_a_fresh_complete_listing(
    presenter: observed.Presenter, admits: bool
) -> None:
    assert observed.fresh(presenter, BOUND, NOW) is admits


def test_only_a_presenting_or_waiting_row_counts_toward_the_presenters() -> None:
    assert observed.joined("presenting") and observed.joined("waiting")
    assert not observed.joined("stopped") and not observed.joined("")
    assert not observed.joined("a-later-state")


def test_the_notice_says_whose_account_reads_and_who_reads_what_is_stored() -> None:
    assert observed.NOTICE_VERSION >= 1
    for words in ("your account", "under your name", "opt in", "Stop presenting"):
        assert words in observed.NOTICE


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
    assert domain.observed_synced(src) and domain.mirror_synced(src)
    # Its copies live in the namespace's mirror, once the source names it.
    assert not domain.has_home(src)
    homed = dataclasses.replace(src, mirror="support.mirror")
    assert domain.has_home(homed) and domain.home(homed)[0] == "support.mirror"


def test_an_observed_source_is_read_by_nobody_with_mirrored_sources_off_or_no_sign_in() -> None:
    off = _rule(mirrors_on=False)
    assert (off.reader_policy, off.reason) == (
        domain.POLICY_UNAVAILABLE,
        domain.REASON_MIRRORED_SOURCES_OFF,
    )
    assert _rule(auth_on=False).reason == domain.REASON_AUTH_OFF
