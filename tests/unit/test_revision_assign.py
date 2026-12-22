"""knowledge.source.worker_assign with a new profile digest on an assigned source approves
a revision of its spec: refused until the revision qualified under its own digest, its
link pattern passed its check and its record proves every rung the source keeps; once
accepted, the revision's report, contract and link pattern become the assigned spec's.
The preview answers as the assignment does."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import LoomServerError
from server.knowledge.app import conformance, contract_admin
from server.knowledge.domain import source_contract
from server.knowledge.domain.contract_choice import DEFAULT_DATA_SET, CardContract
from server.knowledge.domain.modes import Rung
from tests.unit.test_assigned_source import DIGEST, _assign, _preview, _Registry, _row
from tests.unit.test_assigned_source import registry as registry  # the fixture

REVISION = "cd" * 32
PATTERN = "https://notes.example.com/pages/{id}"
CONTRACT = {
    "data_sets": [{"name": DEFAULT_DATA_SET, "words": ["listing"]}],
    "lag_bounds": {"content_s": 600},
    "terms": None,
    "credential_mode": "service",
}


def _report(digest: str = REVISION, *, stage: str = "live", check: Any = None) -> dict[str, Any]:
    """A stored report of every word, `listing` proven and the rest not claimed."""
    results: list[dict[str, Any]] = [
        {"word": word, "outcome": "not_claimed", "reason": "", "fixture": ""}
        for word in source_contract.WORDS
    ]
    results[0] = {"word": "listing", "outcome": "proven", "reason": "", "fixture": "fixtures"}
    report = {
        "spec_digest": digest,
        "stage": stage,
        "api_version": "",
        "results": results,
        "checks": [],
        "ran_at": "2026-03-10T11:58:00+00:00",
        "stored_at": "2026-03-10T12:00:00+00:00",
    }
    if check is not None:
        report[conformance.CHECK_KEY] = check
    return report


def _passed() -> dict[str, str]:
    return {"outcome": "passed", "reason": "", "fixture": ""}


def _recorded(**changes: Any) -> dict[str, Any]:
    """A sync state whose revision record holds `changes` over a live report of the
    revision with a passed check of its link pattern, its contract and its pattern."""
    record = {
        "digest": REVISION,
        "report": _report(check=_passed()),
        "contract": CONTRACT,
        "link_pattern": PATTERN,
        "claimed_at": "2026-03-10T11:50:00+00:00",
        **changes,
    }
    return {
        "cursor": "kept",
        conformance.REVISION_KEY: {
            "digest": REVISION,
            "requested_at": "2026-03-10T11:40:00+00:00",
            "claimed_at": "2026-03-10T11:50:00+00:00",
        },
        conformance.REVISION_RECORD_KEY: record,
        conformance.REPORT_KEY: _report(DIGEST),
    }


def _seed(registry: _Registry, detail: dict[str, Any]) -> None:
    registry.states["notes"] = {"state_value": "ok", "detail": json.dumps(detail)}


def _refused(**changes: Any) -> list[dict[str, Any]]:
    """The refusal of the assignment and of its preview, each as its detail."""
    details = []
    for call in (_assign, _preview):
        with pytest.raises(LoomServerError) as refused:
            call(**changes)
        assert refused.value.status_code == 422
        details.append(refused.value.to_detail())
    return details


@pytest.mark.parametrize(
    "detail",
    [
        {},
        _recorded(report=_report(stage="offline", check=_passed())),
        _recorded(report=_report("ef" * 32, check=_passed())),
        {
            conformance.REVISION_RECORD_KEY: {
                **_recorded()[conformance.REVISION_RECORD_KEY],
                "digest": "ef" * 32,
            }
        },
    ],
    ids=["no record", "offline report", "report of another digest", "record of another digest"],
)
def test_a_revision_with_no_live_report_is_refused(
    registry: _Registry, detail: dict[str, Any]
) -> None:
    """Fails when a new digest is accepted, or previewed as accepted, before a turn bound
    to it reported live under that digest."""
    _assign()
    _seed(registry, detail)
    for refusal in _refused(profile_digest=REVISION):
        assert (refusal["code"], refusal["reason"]) == ("BAD_CONFIG", "revision_unqualified")
        assert "upgrade that worker" in refusal["message"]
    assert len(registry.written) == 1
    assert json.loads(registry.states["notes"]["detail"]) == detail


@pytest.mark.parametrize(
    ("check", "rule", "fixture"),
    [
        (
            {"outcome": "failed", "reason": "link_pattern:no_match", "fixture": "e0/page-2.json"},
            "link_pattern:no_match",
            "e0/page-2.json",
        ),
        (None, "not_checked", ""),
    ],
    ids=["failed", "not run"],
)
def test_a_revision_whose_link_pattern_did_not_pass_is_refused(
    registry: _Registry, check: Any, rule: str, fixture: str
) -> None:
    """Fails when a revision whose declared link pattern failed its fixture check, or was
    never checked, is accepted, or when the refusal names no rule and fixture."""
    _assign()
    _seed(registry, _recorded(report=_report(check=check)))
    for refusal in _refused(profile_digest=REVISION):
        assert (refusal["reason"], refusal["rule"], refusal["fixture"]) == (
            "link_pattern_failed",
            rule,
            fixture,
        )
        assert "fix the pattern or the fixtures" in refusal["message"]
    assert len(registry.written) == 1


def test_a_revision_that_does_not_prove_a_sent_rung_is_refused(registry: _Registry) -> None:
    _assign()
    _seed(registry, _recorded())
    live = {DEFAULT_DATA_SET: {"name": "live"}}
    for refusal in _refused(profile_digest=REVISION, modes=live):
        assert (refusal["reason"], refusal["rung"]) == ("rung_unproven", "live")
    assert len(registry.written) == 1


def test_an_approved_revision_becomes_the_assigned_spec(registry: _Registry) -> None:
    """Fails when an approval writes no row, leaves the revision's record or request
    behind, does not carry its report, contract and link pattern into the assigned keys,
    or loses another key of the sync state."""
    _assign()
    _seed(registry, _recorded())
    preview = _preview(profile_digest=REVISION)
    assert (preview.created, preview.changed) == (False, True)
    assert len(registry.written) == 1
    answer = _assign(profile_digest=REVISION)
    assert answer.changed and answer.contract is not None
    row = registry.written[-1]
    assert conformance.spec_digest(row) == REVISION
    state = registry.states["notes"]
    detail = json.loads(state["detail"])
    assert state["state_value"] == "ok" and detail["cursor"] == "kept"
    assert conformance.REVISION_KEY not in detail
    assert conformance.REVISION_RECORD_KEY not in detail
    assert detail[conformance.REPORT_KEY] == _report(check=_passed())
    assert detail[conformance.PATTERN_KEY] == {"digest": REVISION, "pattern": PATTERN}
    assert detail[conformance.CONTRACT_KEY] == {"digest": REVISION, "contract": CONTRACT}
    # The turn that reported is the digest's last try: no run is due before a day.
    assert detail[conformance.TRIED_KEY] == {
        "digest": REVISION,
        "at": "2026-03-10T12:00:00+00:00",
        "claimed_at": "2026-03-10T11:50:00+00:00",
    }
    at = datetime(2026, 3, 10, 13, 0, tzinfo=UTC)
    assert conformance.qualify_due(detail, REVISION, now=at) is None
    assert conformance.link_pattern_for(row, detail) == PATTERN
    # The same digest again approves nothing and writes nothing.
    before = dict(registry.states)
    assert not _assign(profile_digest=REVISION).changed
    assert registry.states == before


def test_an_approval_beside_a_narrowing_keeps_the_full_turn_the_switch_asks_for(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the approval's write of the sync state, after the switch of the same
    call, drops the full turn the switch asked for, which sends every document to the
    source's new home."""

    async def no_turn(name: str) -> None:
        return None

    monkeypatch.setattr(registry, "turn_holder", no_turn, raising=False)
    _assign()
    _seed(registry, _recorded())
    answer = _assign(profile_digest=REVISION, access="mirrored")
    assert (answer.changed, answer.switch) == (True, "narrow")
    detail = json.loads(registry.states["notes"]["detail"])
    assert detail["full"] is True and detail["requested_at"]
    assert detail[conformance.REPORT_KEY] == _report(check=_passed())
    assert conformance.REVISION_RECORD_KEY not in detail
    assert answer.contract is not None and answer.contract.link_pattern is not None
    assert answer.contract.link_pattern.proven


def test_an_approval_is_refused_for_a_rung_the_card_keeps_and_the_record_does_not_prove(
    registry: _Registry,
) -> None:
    """Fails when the rung the source is read at is dropped, or kept unproven, by an
    approval sent with no contract field."""
    detail = _recorded()
    src = _row(profile_digest=DIGEST)
    kept = CardContract(mode_choices={DEFAULT_DATA_SET: Rung("live")})
    refused = contract_admin.approval_refusal(src, detail, kept, REVISION)
    assert refused is not None and refused.reason == "rung_unproven"
    assert refused.extra["rung"] == "live"
    copies_none = CardContract(mode_choices={DEFAULT_DATA_SET: Rung("none")})
    assert contract_admin.approval_refusal(src, detail, copies_none, REVISION) is None
    no_record = contract_admin.approval_refusal(src, {}, copies_none, REVISION)
    assert no_record is not None and no_record.reason == "revision_unqualified"
