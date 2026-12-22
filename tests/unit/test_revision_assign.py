"""knowledge.source.worker_assign with a new profile digest on an assigned source approves
a revision of its spec: refused until the revision qualified under its own digest, its
link pattern passed its check and its record proves every rung the source keeps; once
accepted, the revision's report, contract and link pattern become the assigned spec's.
A rung an admin chose on the card is held to its words alone, and the card is written
only for what the call sends. The preview answers as the assignment does."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import LoomServerError
from server.knowledge.app import conformance, contract_view
from server.knowledge.domain import source_contract
from server.knowledge.domain.contract_choice import DEFAULT_DATA_SET, CardContract
from server.knowledge.domain.modes import Rung
from tests.unit.test_assigned_source import DIGEST, _assign, _preview, _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_contract_admin_scope import _Cards
from tests.unit.test_contract_admin_scope import cards as cards  # the fixture

REVISION = "cd" * 32
OTHER = "ef" * 32  # a later revision
PATTERN = "https://notes.example.com/pages/{id}"
CONTRACT = {
    "data_sets": [{"name": DEFAULT_DATA_SET, "words": ["listing"]}],
    "lag_bounds": {"content_s": 600},
    "terms": None,
    "credential_mode": "service",
}


def _report(
    digest: str = REVISION,
    *,
    stage: str = "live",
    check: Any = None,
    proven: tuple[str, ...] = ("listing",),
) -> dict[str, Any]:
    """A stored report of every word, `proven` proven and the rest not claimed."""
    results: list[dict[str, Any]] = [
        {"word": word, "outcome": "proven", "reason": "", "fixture": "fixtures"}
        if word in proven
        else {"word": word, "outcome": "not_claimed", "reason": "", "fixture": ""}
        for word in source_contract.WORDS
    ]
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
    ("check", "rule", "fixture", "advice"),
    [
        (
            {"outcome": "failed", "reason": "link_pattern:no_match", "fixture": "e0/page-2.json"},
            "link_pattern:no_match",
            "e0/page-2.json",
            "fix the pattern or the fixtures",
        ),
        (None, "not_checked", "", "declare a conformance block with fixtures"),
    ],
    ids=["failed", "not run"],
)
def test_a_revision_whose_link_pattern_did_not_pass_is_refused(
    registry: _Registry, check: Any, rule: str, fixture: str, advice: str
) -> None:
    """Fails when a revision whose declared link pattern failed its fixture check, or was
    never checked, is accepted, or when the refusal names no rule and fixture, or says a
    check that never ran failed."""
    _assign()
    _seed(registry, _recorded(report=_report(check=check)))
    for refusal in _refused(profile_digest=REVISION):
        assert (refusal["reason"], refusal["rule"], refusal["fixture"]) == (
            "link_pattern_failed",
            rule,
            fixture,
        )
        assert advice in refusal["message"]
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


def test_an_approval_keeps_a_request_for_another_revision(registry: _Registry) -> None:
    """Fails when approving a revision that reported drops a request made since for
    another revision, which no turn would then qualify and nobody would be told of."""
    _assign()
    later = conformance.revision_request(OTHER, "2026-03-10T11:55:00+00:00")
    _seed(registry, _recorded() | later)
    assert _assign(profile_digest=REVISION).changed
    detail = json.loads(registry.states["notes"]["detail"])
    assert detail[conformance.REVISION_KEY] == later[conformance.REVISION_KEY]
    assert conformance.REVISION_RECORD_KEY not in detail
    at = datetime(2026, 3, 10, 13, 0, tzinfo=UTC)
    held = [REVISION, OTHER]
    due = conformance.revision_due(
        detail, REVISION, now=at, held=held, features=[conformance.QUALIFY_REVISION]
    )
    assert due == OTHER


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


def _choices(rung: dict[str, Any]) -> str:
    """The card's `mode_choices` column holding `rung` for the one data set."""
    return json.dumps({DEFAULT_DATA_SET: {"days": None, "ttl_s": None, **rung}}, sort_keys=True)


def test_an_approval_is_refused_for_a_rung_the_card_keeps_and_the_record_does_not_prove(
    registry: _Registry, cards: _Cards
) -> None:
    """Fails when an approval sent with no contract field drops a rung an admin chose on
    the card that the revision's record does not prove, or writes the row, the sync state
    or the card before it refuses; or when the waiting revision's view does not refuse it
    as the assignment does."""
    first = _assign()
    cards.store(first.source_id, mode_choices=_choices({"name": "live"}))
    detail = _recorded()
    _seed(registry, detail)
    for refusal in _refused(profile_digest=REVISION):
        assert (refusal["reason"], refusal["rung"], refusal["missing"]) == (
            "rung_unproven",
            "live",
            ["live_ops"],
        )
        assert "not proven by the revision" in refusal["message"]
    assert len(registry.written) == 1 and cards.written == []
    assert json.loads(registry.states["notes"]["detail"]) == detail
    src = registry.rows["notes"]
    kept = CardContract(mode_choices={DEFAULT_DATA_SET: Rung("live")})
    waiting = contract_view.revision_view(src, detail, kept)
    assert waiting is not None and (waiting.approvable, waiting.refusal) == (
        False,
        "rung_unproven",
    )
    copies_none = CardContract(mode_choices={DEFAULT_DATA_SET: Rung("none")})
    passing = contract_view.revision_view(src, detail, copies_none)
    assert passing is not None and (passing.approvable, passing.refusal) == (True, "")


def test_an_approval_keeps_the_rung_an_admin_chose_that_the_revision_proves(
    registry: _Registry, cards: _Cards
) -> None:
    """Fails when the approval of a revision that proves the rung an admin chose changes
    the rung the source is read at, or rewrites the card."""
    first = _assign()
    cards.store(first.source_id, mode_choices=_choices({"name": "live"}))
    words = ("listing", "live_ops")
    contract = {**CONTRACT, "data_sets": [{"name": DEFAULT_DATA_SET, "words": list(words)}]}
    detail = _recorded(report=_report(check=_passed(), proven=words), contract=contract)
    detail[conformance.REPORT_KEY] = _report(DIGEST, proven=words)
    _seed(registry, detail)
    kept = CardContract(mode_choices={DEFAULT_DATA_SET: Rung("live")})
    before = contract_view.view(registry.rows["notes"], detail, kept, admin=True)
    assert before.data_sets[0].mode.computed.name == "live"
    answer = _assign(profile_digest=REVISION)
    assert answer.changed and answer.contract is not None
    (data_set,) = answer.contract.data_sets
    assert data_set.mode.computed == before.data_sets[0].mode.computed
    assert data_set.mode.admin_choice is not None and data_set.mode.admin_choice.name == "live"
    assert cards.written == []


def test_a_kept_rung_is_cut_by_the_revisions_terms_and_bounds_not_refused(
    registry: _Registry, cards: _Cards
) -> None:
    """Fails when a rung an admin chose is refused an approval for what the revision's
    terms or permissions bound allow rather than for its words: those cut the rung in
    the view, as any spec's do, and the card keeps the choice."""
    first = _assign()
    cards.store(first.source_id, mode_choices=_choices({"name": "cache", "ttl_s": 3600}))
    words = ("listing", "live_ops")
    contract = {
        "data_sets": [{"name": DEFAULT_DATA_SET, "words": list(words)}],
        "lag_bounds": {"permissions_s": 600},
        "terms": {"storage": "forbidden"},
        "credential_mode": "service",
    }
    _seed(registry, _recorded(report=_report(check=_passed(), proven=words), contract=contract))
    answer = _assign(profile_digest=REVISION)
    assert answer.changed and answer.contract is not None
    (data_set,) = answer.contract.data_sets
    assert (data_set.mode.computed.name, data_set.mode.terms_ceiling.name) == ("live", "live")
    assert data_set.mode.admin_choice is not None and data_set.mode.admin_choice.ttl_s == 3600
    assert cards.written == []


@pytest.mark.parametrize(
    "column",
    ['{"documents": {"name": "someday"}}', _choices({"name": "delegated"})],
    ids=["unreadable", "off the ladder"],
)
def test_an_approval_leaves_a_choice_this_build_does_not_rank(
    registry: _Registry, cards: _Cards, column: str
) -> None:
    """Fails when an approval sent with no contract field fails on, or rewrites, a stored
    choice this build cannot read or rank, which a later build may have written: it reads
    as `none`, which every revision proves, and only a call's `modes` replaces it."""
    first = _assign()
    cards.store(first.source_id, mode_choices=column)
    _seed(registry, _recorded())
    answer = _assign(profile_digest=REVISION)
    assert answer.changed and answer.contract is not None
    assert answer.contract.data_sets[0].mode.computed.name == "none"
    assert cards.written == []
