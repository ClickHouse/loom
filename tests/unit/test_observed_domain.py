"""Observed access's pure rules (server/knowledge/domain/observed.py) and the access word
(server/knowledge/domain/sources.py): which presenter rows count toward a source's
presenters, and who reads an observed source's copies.

A defect these fail on: a stopped row or a state this build does not know counted toward
the cap, a renumbered migration the add's fleet gate would wait on, an access word the
contract does not name, an observed source read by the whole namespace or served with
mirrored sources off, and its rows in the mirror keyed by its name, which a source added
again under it would share.
"""

from __future__ import annotations

import dataclasses
import hashlib
from pathlib import Path

from server.knowledge.domain import observed
from server.knowledge.domain import sources as domain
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
