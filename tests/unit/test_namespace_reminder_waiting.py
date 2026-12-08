"""What the weekly reminder counts beyond stewardship: the pending proposals with the
days the oldest has waited, the open problem reports and the pending drafts. The pass of
test_namespace_reminder_worker runs with the real `waiting` over three reads that answer
from lists, so a test sets what a namespace holds and reads the task the pass posts. The
statements run on the server's store in tests/integration/test_namespace_reminder.py."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.knowledge.app.report_counts import OpenReportCounts
from server.memory.app import reminders as app
from server.memory.domain import reminders as rules
from server.memory.domain.definitions import PRIVATE_CANDIDATE_KINDS
from server.memory.domain.stewardship import DUE_WINDOW_DAYS
from tests.unit.test_namespace_reminder_worker import (  # noqa: F401 — fixtures
    NOW,
    SETTLED,
    Field,
    _outcome,
    land,
)
from tests.unit.test_task_inbox import ORG, fake  # noqa: F401 — fixture
from tests.unit.test_task_reminder_post import desk  # noqa: F401 — fixture

# The function the pass calls on a server; the `land` fixture replaces it with a stand-in.
_WAITING = app.waiting
ZEROS = {
    "proposals_pending": 0,
    "proposals_oldest_days": 0,
    "reports_open": 0,
    "drafts_pending": 0,
}
# What a draft row holds beside its status: none of it may reach a task.
TERM, DRAFT_KEY = "net revenue retention", "definition/net-revenue-retention"


@dataclass
class Counted:
    """What each namespace holds, by read, and the read that fails for one of them."""

    land: Field
    # (pending, days the oldest has waited)
    proposals: dict[str, tuple[int, int]] = field(default_factory=dict)
    # (missing, incorrect, outdated)
    reports: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    drafts: dict[str, int] = field(default_factory=dict)
    # (read, namespace) whose read raises.
    broken: tuple[str, str] = ("", "")
    # The arguments of each drafts read.
    asked: list[tuple[str, dict[str, Any], Any]] = field(default_factory=list)

    def _read(self, read: str, org: str, namespace: str) -> None:
        assert org == ORG
        self.land.log.append(f"{read}:{namespace}")
        if (read, namespace) == self.broken:
            raise RuntimeError(f"the {read} of {namespace} could not be read")

    async def proposal_queue(self, org: str, namespace: str) -> dict[str, int]:
        self._read("proposals", org, namespace)
        pending, oldest_days = self.proposals.get(namespace, (0, 0))
        return {"pending": pending, "oldest_days": oldest_days}

    async def open_report_counts(self, org: str, namespace: str) -> OpenReportCounts:
        self._read("reports", org, namespace)
        missing, incorrect, outdated = self.reports.get(namespace, (0, 0, 0))
        return OpenReportCounts(missing, incorrect, outdated, None)

    async def quality_by_namespace(
        self, where: str, params: dict[str, Any], private_namespaces: list[str] | None
    ) -> list[dict[str, Any]]:
        self._read("drafts", params["org"], params["ns"])
        self.asked.append((where, params, private_namespaces))
        pending = self.drafts.get(params["ns"])
        if pending is None:
            return []
        return [
            {
                "namespace": params["ns"],
                "pending": pending,
                "promoted": 7,
                "rejected": 1,
                "approve_ratio": 0.875,
                # Columns the statement does not select: a row that held them must not
                # carry them into the brief.
                "memory_key": DRAFT_KEY,
                "proposed_value": f"{TERM} is the revenue kept from a cohort.",
            }
        ]

    def brief(self, namespace: str) -> dict[str, Any]:
        (task,) = self.land.tasks(namespace)
        brief: dict[str, Any] = json.loads(task["brief"])
        return brief


@pytest.fixture
def counted(land: Field, monkeypatch: pytest.MonkeyPatch) -> Iterator[Counted]:  # noqa: F811
    held = Counted(land)
    monkeypatch.setattr(app, "waiting", _WAITING)
    monkeypatch.setattr(app.curator_store, "proposal_queue", held.proposal_queue)
    monkeypatch.setattr(app, "open_report_counts", held.open_report_counts)
    monkeypatch.setattr(app.learnings, "quality_by_namespace", held.quality_by_namespace)
    yield held


async def test_a_proposal_waiting_15_days_alone_posts(counted: Counted) -> None:
    """Fails when the oldest pending proposal's days cause no post, or the brief lacks
    the count or the days."""
    await counted.land.add("team", SETTLED)
    counted.proposals["team"] = (4, 15)
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    brief = counted.brief("team")
    assert brief["waiting"] == {**ZEROS, "proposals_pending": 4, "proposals_oldest_days": 15}
    assert brief["objective"] == "Waiting in team: 4 pending proposals (oldest 15 days)."
    assert (brief["accounts"], brief["responsible"]) == ([], [])


async def test_a_proposal_waiting_3_days_alone_posts_nothing(counted: Counted) -> None:
    """Fails when a pending proposal posts by its count, or before the oldest has
    waited the days a review is due in."""
    assert rules.TRIGGERS["proposals_oldest_days"] == DUE_WINDOW_DAYS == 14
    assert "proposals_pending" not in rules.TRIGGERS
    await counted.land.add("team", SETTLED)
    for days in (3, 13):
        counted.proposals["team"] = (40, days)
        assert (await counted.land.run())[0] == _outcome(namespaces=1)
    assert counted.land.tasks() == []
    counted.proposals["team"] = (40, 14)
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)


async def test_an_open_report_alone_posts(counted: Counted) -> None:
    """Fails when open reports are not counted, or one of them causes no post."""
    await counted.land.add("quiet", SETTLED)
    await counted.land.add("team", SETTLED)
    counted.reports["team"] = (0, 1, 0)
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1)
    assert [t["namespace"] for t in counted.land.tasks()] == ["team"]
    brief = counted.brief("team")
    assert brief["waiting"] == {**ZEROS, "reports_open": 1}
    assert brief["objective"] == "Waiting in team: 1 open report."


async def test_reports_open_sums_the_three_kinds(counted: Counted) -> None:
    """Fails when a kind of report is left out of the count."""
    counted.reports["team"] = (1, 2, 4)
    assert (await app.waiting(ORG, "team", NOW))["reports_open"] == 7


async def test_a_pending_draft_alone_posts_and_only_its_count_is_sent(counted: Counted) -> None:
    """Fails when a draft's term or key reaches the task, when the read counts no
    private kind or leaves the namespace's scope, or when a draft causes no post."""
    await counted.land.add("team", SETTLED)
    counted.drafts["team"] = 2
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    (task,) = counted.land.tasks("team")
    brief = counted.brief("team")
    assert brief["waiting"] == {**ZEROS, "drafts_pending": 2}
    assert brief["objective"] == "Waiting in team: 2 drafts to review."
    stored = json.dumps(task, default=str)
    assert TERM not in stored and DRAFT_KEY not in stored
    # Every private kind, of this namespace alone, with no kind withheld: the pass
    # reads as the namespace's admin lists.
    ((where, params, private_namespaces),) = counted.asked
    assert "org = {org:String} AND namespace = {ns:String}" in where
    assert "source_kind IN {kinds:Array(String)}" in where
    # A draft a redaction blanked is not open for review.
    assert "proposed_value != ''" in where
    assert params == {"org": ORG, "ns": "team", "kinds": list(PRIVATE_CANDIDATE_KINDS)}
    assert private_namespaces is None
    assert {"knowledge_gap", "query_history", "curator_draft"} == set(PRIVATE_CANDIDATE_KINDS)


@pytest.mark.parametrize("read", ["proposals", "reports", "drafts"])
async def test_a_count_that_cannot_be_read_skips_the_namespace(counted: Counted, read: str) -> None:
    """Fails when a task is posted from the counts that were read, or when one
    namespace's failed read stops the namespaces after it."""
    for namespace in ("broken", "team"):
        await counted.land.add(namespace, SETTLED)
        counted.reports[namespace] = (1, 0, 0)
        counted.drafts[namespace] = 3
        counted.proposals[namespace] = (2, 20)
    counted.broken = (read, "broken")
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1, failed=1)
    assert [t["namespace"] for t in counted.land.tasks()] == ["team"]
    # A later pass reads the namespace again, and posts once the read answers.
    counted.broken = ("", "")
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1)
    assert sorted(t["namespace"] for t in counted.land.tasks()) == ["broken", "team"]


async def test_a_restricted_namespace_reads_the_counts_after_the_audit_row(
    counted: Counted,
) -> None:
    """Fails when a count of a restricted namespace is read before the worker-access
    audit row is written, or is read at all when the row is not."""
    await counted.land.add("vault", SETTLED)
    counted.land.served["vault"] = "restricted"
    counted.reports["vault"] = (1, 0, 0)
    assert (await counted.land.run())[0] == _outcome(namespaces=1, posted=1)
    reads = counted.land.reads()
    assert reads[:2] == ["audit:vault", "attention:vault"]
    assert sorted(reads[2:]) == ["drafts:vault", "proposals:vault", "reports:vault"]

    await counted.land.add("vault-2", SETTLED)
    counted.land.served["vault-2"] = "restricted"
    counted.land.audit_fails = True
    counted.land.log.clear()
    assert (await counted.land.run())[0] == _outcome(namespaces=2, failed=2)
    assert counted.land.reads() == []


async def test_an_empty_namespace_counts_four_zeros_and_posts_by_the_reviews_alone(
    counted: Counted,
) -> None:
    """Fails when a namespace with no proposal, report or draft posts by its counts, or
    its brief leaves a zero out."""
    await counted.land.add("quiet", SETTLED)
    await counted.land.add("team")
    assert (await counted.land.run())[0] == _outcome(namespaces=2, posted=1)
    brief = counted.brief("team")
    assert brief["waiting"] == ZEROS
    assert brief["objective"] == "Waiting in team: 2 overdue."


def test_the_objective_names_each_count_above_zero() -> None:
    """Fails when a count above zero has no clause, a zero has one, the clauses come
    before the review clauses, or the oldest proposal's days get a clause of their own."""
    waiting = {
        "proposals_pending": 4,
        "proposals_oldest_days": 15,
        "reports_open": 1,
        "drafts_pending": 2,
    }
    assert rules.objective("team", {"overdue": 3, "current": 9}, 1, waiting) == (
        "Waiting in team: 3 overdue, 1 with nobody to act, "
        "4 pending proposals (oldest 15 days), 1 open report, 2 drafts to review."
    )
    one = {"proposals_pending": 1, "proposals_oldest_days": 1, "reports_open": 2}
    assert rules.objective("team", {}, 0, {**ZEROS, **one}) == (
        "Waiting in team: 1 pending proposal (oldest 1 day), 2 open reports."
    )
    # A proposal filed today has waited no whole day.
    today = {**ZEROS, "proposals_pending": 2, "drafts_pending": 1}
    assert rules.objective("team", {"due": 1}, 0, today) == (
        "Waiting in team: 1 due soon, 2 pending proposals, 1 draft to review."
    )
    assert set(rules.WAITING_WORDS) | {rules.OLDEST_PROPOSAL} == set(ZEROS)


def test_an_unknown_key_is_written_by_its_name() -> None:
    """Fails when a key the module has no clause for is dropped from the objective or
    needs an edit there to be read."""
    waiting = {**ZEROS, "reports_open": 1, "checks_failed": 3, "sources_unreachable": 0}
    assert rules.objective("team", {}, 0, waiting) == (
        "Waiting in team: 1 open report, 3 checks failed."
    )
    brief = rules.brief(
        "team",
        "2026-W11",
        by_state={},
        nobody_to_act=0,
        should_act={},
        waiting=waiting,
        public_base_url="https://loom.example.com",
    )
    assert brief["waiting"] == dict(sorted(waiting.items()))
