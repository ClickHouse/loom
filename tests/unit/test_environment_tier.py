"""`server.core.environment_tier`: the check of a source's tier against the deployment's,
the override that binds to one pair of tiers, its stored form, its wire view and its
audit block."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime

import pytest

from server.core import environment_tier as et
from server.observability import audit

AT = datetime(2026, 3, 4, 5, 6, 7, 891_234, tzinfo=UTC)


def _override(tier: str = "production", deployment: str = "staging") -> et.TierOverride:
    return et.TierOverride("shared fixture", "human:ada", AT, tier, deployment)


@pytest.mark.parametrize(
    ("deployment", "tier"), list(itertools.product(["", *et.TIERS], ["", *et.TIERS]))
)
@pytest.mark.parametrize("with_override", [False, True])
def test_every_pair_of_tiers_checks_as_its_table_row(
    deployment: str, tier: str, with_override: bool
) -> None:
    """Fails when a row of the check's table answers another state, a tier other than the
    one checked, or an override outside state `override`."""
    stored = _override(tier, deployment) if with_override and tier and deployment else None
    c = et.check(deployment, tier, stored)
    if not deployment:
        expected = ("unchecked", tier)
    elif not tier:
        expected = ("inherited", deployment)
    elif tier == deployment:
        expected = ("match", tier)
    elif stored is not None:
        expected = ("override", tier)
    else:
        expected = ("mismatch", tier)
    assert (c.state, c.tier, c.deployment_tier) == (*expected, deployment)
    assert (c.override is not None) == (c.state == "override")
    assert et.held(c) == (c.state == "mismatch")


def test_an_override_binds_to_its_pair_of_tiers() -> None:
    """Fails when an override granted on a staging deployment lets the source run on a
    development one, or one for another source tier counts."""
    granted = _override("production", "staging")
    assert et.check("development", "production", granted).state == "mismatch"
    assert et.check("staging", "development", granted).state == "mismatch"
    assert et.check("staging", "production", granted).state == "override"


def test_a_grant_needs_a_mismatch_and_a_reason() -> None:
    """Fails when an empty or blank reason, one past the bound, or a check that is no
    mismatch grants an override, or a granted reason is not stripped."""
    mismatch = et.check("staging", "production", None)
    for reason in ("", "   ", "x" * (et.REASON_CHARS + 1)):
        with pytest.raises(ValueError):
            et.grant(mismatch, reason=reason, by="human:ada", at=AT)
    with pytest.raises(ValueError):
        et.grant(et.check("staging", "staging", None), reason="why", by="human:ada", at=AT)
    o = et.grant(mismatch, reason="  shared fixture ", by="human:ada", at=AT)
    assert (o.reason, o.tier, o.deployment_tier) == ("shared fixture", "production", "staging")


def test_the_refusal_names_the_source_and_both_tiers_and_no_wire_field() -> None:
    """Fails when the 422 does not name the source and both tiers, carries them in its
    detail, or names the reason field, which no agent may send."""
    refused = et.refusal(et.check("staging", "production", None), what="source 'docs'")
    text = str(refused)
    assert "source 'docs'" in text and "'production'" in text and "'staging'" in text
    assert "tier_override_reason" not in text
    assert refused.status_code == 422
    assert refused.extra["reason"] == "tier_mismatch"
    assert (refused.extra["tier"], refused.extra["deployment_tier"]) == ("production", "staging")


def test_an_override_reads_back_from_its_stored_form() -> None:
    """Fails when the stored form does not read back, is not sorted with a UTC time in
    milliseconds, or '' stores something."""
    o = _override()
    raw = et.override_json(o)
    assert json.loads(raw)["at"] == "2026-03-04T05:06:07.891Z"
    assert list(json.loads(raw)) == sorted(json.loads(raw))
    back = et.override_from_json(raw)
    assert back is not None
    assert (back.reason, back.by, back.tier, back.deployment_tier) == (
        o.reason,
        o.by,
        o.tier,
        o.deployment_tier,
    )
    assert back.at == o.at.replace(microsecond=891_000)
    assert et.override_json(None) == ""


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        json.dumps({"reason": "r", "by": "b", "at": "2026-01-01T00:00:00Z", "tier": "production"}),
        json.dumps(
            {
                "reason": "r",
                "by": "b",
                "at": "2026-01-01T00:00:00Z",
                "tier": "qa",
                "deployment_tier": "staging",
            }
        ),
        json.dumps(
            {
                "reason": "r",
                "by": "b",
                "at": "yesterday",
                "tier": "production",
                "deployment_tier": "staging",
            }
        ),
    ],
)
def test_an_unreadable_override_is_none(raw: str) -> None:
    """Fails when garbage, a missing key, an unknown tier or a bad time reads as an
    override, which would let a mismatched source run."""
    assert et.override_from_json(raw) is None


def test_the_view_shows_the_reason_to_an_admin_only() -> None:
    """Fails when a viewer reads the override's reason, an admin does not, or a state
    other than `override` shows an override."""
    c = et.check("staging", "production", _override())
    shown = et.view(c, admin=False)
    assert shown.override is not None and shown.override.reason is None
    assert (shown.override.by, shown.override.at) == ("human:ada", AT)
    admin = et.view(c, admin=True)
    assert admin.override is not None and admin.override.reason == "shared fixture"
    assert et.view(et.check("staging", "staging", _override()), admin=True).override is None


def test_the_audit_block_holds_the_reason_as_the_audit_digest_only() -> None:
    """Fails when the override's audit block differs from `audit.digest` of the reason or
    carries the reason's text."""
    o = _override()
    block = et.override_audit(o)
    assert block["reason"] == audit.digest(o.reason)
    assert (block["tier"], block["deployment_tier"], block["by"]) == (
        "production",
        "staging",
        "human:ada",
    )
    assert o.reason not in json.dumps(block)


def test_a_stored_check_reads_its_override_and_holds_on_one_it_cannot_read() -> None:
    """Fails when the check of a stored row reads its override otherwise than `check`, or
    lets a mismatch serve on an override this build cannot read."""
    stored = et.override_json(_override())
    assert et.check_stored("staging", "production", stored).state == "override"
    assert et.check_stored("staging", "production", "{").state == "mismatch"
    assert et.check_stored("", "production", "{").state == "unchecked"


@pytest.mark.parametrize(
    ("deployment", "tier", "kept"),
    [
        pytest.param("staging", "production", True, id="binds-the-pair"),
        pytest.param("", "production", True, id="no-deployment-tier-same-source-tier"),
        pytest.param("", "development", False, id="no-deployment-tier-other-source-tier"),
        pytest.param("staging", "staging", False, id="match"),
        pytest.param("staging", "", False, id="inherited"),
        pytest.param("development", "production", False, id="another-pair"),
    ],
)
def test_a_tier_write_keeps_an_override_only_while_it_applies(
    deployment: str, tier: str, kept: bool
) -> None:
    """Fails when a write of a source's tier drops an override that still binds the pair,
    or one the next check of a tiered deployment would read, or keeps one that no longer
    applies."""
    stored = _override("production", "staging")
    c = et.check(deployment, tier, stored)
    assert et.kept_override(c, stored) == (stored if kept else None)


def test_a_read_lists_no_tier_where_nothing_is_checked() -> None:
    """Fails when a source with no tier on a deployment with none lists a tier or a check,
    or one with a tier there hides that it is unchecked."""
    assert et.listed(et.check("", "", None), "", admin=True) == (None, None)
    tier, shown = et.listed(et.check("", "production", None), "production", admin=True)
    assert tier == "production" and shown is not None and shown.state == "unchecked"
    tier, shown = et.listed(et.check("staging", "", None), "", admin=False)
    assert tier is None and shown is not None and shown.state == "inherited"
