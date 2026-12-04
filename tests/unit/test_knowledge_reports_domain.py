"""The report rules in `server.knowledge.domain.reports`: targets, evidence references
and the transitions a maintainer action makes."""

from __future__ import annotations

import pytest

from server.knowledge.domain.reports import (
    MAX_EVIDENCE,
    ReportRefused,
    after_evidence,
    check_action,
    check_evidence,
    check_target,
    next_state,
)


def test_a_missing_knowledge_report_needs_no_target() -> None:
    check_target("missing", "", "")


@pytest.mark.parametrize("kind", ["incorrect", "outdated"])
def test_an_incorrect_or_outdated_report_names_its_target(kind: str) -> None:
    with pytest.raises(ReportRefused, match="names the memory or document"):
        check_target(kind, "", "")
    check_target(kind, "memory", "deploy_config")


def test_a_target_has_both_its_kind_and_its_key() -> None:
    with pytest.raises(ReportRefused, match="names its memory key"):
        check_target("incorrect", "document", "")
    with pytest.raises(ReportRefused, match="needs target_kind"):
        check_target("missing", "", "doc-1")


def test_only_a_document_names_the_doc_id_it_was_read_as() -> None:
    with pytest.raises(ReportRefused, match="names the target_doc_id"):
        check_target("incorrect", "document", "gdrive:plan")
    check_target("incorrect", "document", "gdrive:plan", "doc-1")
    with pytest.raises(ReportRefused, match="only for a document"):
        check_target("incorrect", "memory", "deploy_config", "doc-1")


def test_evidence_keeps_order_and_drops_repeats() -> None:
    refs = ["gap:g1", "run:r-9", "gap:g1", "reflection:x.1"]
    assert check_evidence(refs) == ["gap:g1", "run:r-9", "reflection:x.1"]


@pytest.mark.parametrize("ref", ["memory:k", "gap:", "run", "gap:has space", "run:" + "x" * 129])
def test_evidence_refuses_an_unknown_or_malformed_reference(ref: str) -> None:
    with pytest.raises(ReportRefused, match="evidence reference"):
        check_evidence([ref])


def test_evidence_is_bounded() -> None:
    with pytest.raises(ReportRefused, match=f"at most {MAX_EVIDENCE}"):
        check_evidence([f"run:r{i}" for i in range(MAX_EVIDENCE + 1)])
    # Repeats do not count toward the bound.
    refs = [f"run:r{i}" for i in range(MAX_EVIDENCE)]
    assert check_evidence(refs + refs[:5]) == refs


@pytest.mark.parametrize(
    ("state", "action", "after"),
    [
        ("open", "take", "taken"),
        ("taken", "take", "taken"),
        ("taken", "release", "open"),
        ("open", "request_evidence", "needs_evidence"),
        ("taken", "resolve", "resolved"),
        ("needs_evidence", "dismiss", "dismissed"),
        ("resolved", "reopen", "open"),
        ("dismissed", "reopen", "open"),
    ],
)
def test_maintainer_actions_move_the_report(state: str, action: str, after: str) -> None:
    assert next_state(state, action) == after


@pytest.mark.parametrize(
    ("state", "action"),
    [("resolved", "take"), ("dismissed", "resolve"), ("open", "release"), ("open", "reopen")],
)
def test_an_action_that_does_not_apply_is_refused(state: str, action: str) -> None:
    with pytest.raises(ReportRefused):
        next_state(state, action)


@pytest.mark.parametrize("action", ["dismiss", "request_evidence", "reopen"])
def test_these_actions_say_why(action: str) -> None:
    with pytest.raises(ReportRefused, match="needs a reason"):
        check_action(action, reason="  ", resolution_revision="")
    check_action(action, reason="duplicate of another report", resolution_revision="")


def test_a_resolution_names_the_published_revision() -> None:
    with pytest.raises(ReportRefused, match="published revision"):
        check_action("resolve", reason="", resolution_revision="")
    check_action("resolve", reason="", resolution_revision="memory:deploy_config@7")
    with pytest.raises(ReportRefused, match="only for resolve"):
        check_action("take", reason="", resolution_revision="memory:deploy_config@7")


@pytest.mark.parametrize(
    ("state", "assignee", "after"),
    [
        ("needs_evidence", "maintainer-a", "taken"),
        ("needs_evidence", "", "open"),
        ("taken", "maintainer-a", "taken"),
        ("open", "", "open"),
    ],
)
def test_evidence_from_the_reporter_returns_the_report(
    state: str, assignee: str, after: str
) -> None:
    assert after_evidence(state, assignee) == after


def test_a_closed_report_takes_no_more_evidence() -> None:
    with pytest.raises(ReportRefused, match="takes no more evidence"):
        after_evidence("dismissed", "")
