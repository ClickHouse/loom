"""namespace.worklist: kinds in the fixed order with each kind's whole count, a kind
above the caller's role named and never counted, a kind whose lister fails named as
unavailable, `kinds` choosing what is listed, the reviews that need a person as entries
in the stewardship list's order, the facts whose cited document changed or is gone as the
citing rule names them, the curator's drafted answers listed to an admin without their
text, the corrections that stopped or whose plan waits listed to an admin whole and to a
writer by opener, the served sum on every call, each item's steward from the one stewardship read,
the runs a key was served to with nulls where they were not read, the authority's head
check after the limit, every read inside the published barrier, and no partial answer
from the statements."""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import inspect
import json
import logging
import math
import re
import time
import uuid
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any, NamedTuple, cast, get_args

import pytest
from clickhouse_connect.driver.binding import format_bind_value
from pydantic import ValidationError

from server.assistant.app import feedback as feedback_app
from server.assistant.store import feedback as feedback_store
from server.auth import agents, field_access, namespace_labels
from server.code.domain.index.repos import RegistryUnread
from server.core import ch_params
from server.core.ch import sequential_reads, sequential_reads_var, statement_timeout_var
from server.core.errors import BackendUnavailableError, OverloadedError
from server.core.field_classes import Declaration, Held
from server.core.label_scope import LabelScope
from server.core.naming import SENTINEL
from server.identity.api import models_worklist
from server.identity.api.models_worklist import (
    NamespaceWorklistInput,
    NamespaceWorklistOutput,
    WorklistEntry,
    WorklistItem,
)
from server.identity.app import (
    code_refs,
    namespace_ontology,
    namespace_validate,
    namespace_worklist,
    ontology_worklist,
    skill_worklist,
)
from server.identity.app import skills as skills_app
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, read_filters_bound
from server.identity.store import skills as skills_store
from server.knowledge.app import field_masking, link_audits, suite_stores
from server.knowledge.app import worklist as knowledge_worklist
from server.knowledge.domain.drafts import OpenCounts, OpenDraft, OpenRow
from server.knowledge.domain.link_audits import serving_of
from server.knowledge.domain.reports import ReportPage
from server.knowledge.domain.section_split import detect_sections
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import corrections as corrections_store
from server.knowledge.store import reports as reports_store
from server.memory.api.models_kinds import KindState
from server.memory.api.models_lifecycle import (
    DefinitionClaim,
    DefinitionDispute,
    MemoryDefinitionsDisputesOutput,
)
from server.memory.api.models_stewardship import StewardshipItem, StewardshipReview
from server.memory.api.models_trust import CheckFlagOut, Confirmation, Origin
from server.memory.app import (
    clean_up,
    curator_citing,
    items_gone,
    labelled_list,
    link_suggestions,
    names_replaced,
    names_replaced_worklist,
    publish_requests,
    upstream_worklist,
    user_corrections_worklist,
)
from server.memory.app import decision_owners as decision_owners_app
from server.memory.app import definition_disputes as disputes_app
from server.memory.app import entity_suggestions as entity_suggestions_app
from server.memory.app import stewardship as stewardship_app
from server.memory.app import worklist as worklist_app
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from server.memory.domain import curator as curator_codes
from server.memory.domain import replaced_names, trust
from server.memory.domain import stewardship as stewardship_rules
from server.memory.domain import worklist as worklist_rules
from server.memory.domain.clean_up import Group
from server.memory.domain.decision_schema import Basis
from server.memory.domain.definition_disputes import ALLOWED, ALTERNATIVES, BOTH_STAND, State
from server.memory.domain.definitions import (
    CURATOR_DRAFT_KIND,
    LIVE_OPERATION_DRAFT_KIND,
    OPEN_DRAFT_COLUMNS,
    PRIVATE_CANDIDATE_KINDS,
)
from server.memory.domain.finding_history import shown_worklist
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.review_state import DEFAULT_KINDS, MINED_ORIGINS
from server.memory.domain.worklist import (
    ENTITY_SUGGESTION,
    EVIDENCE_CHANGED,
    GRADED_COVERS,
    KINDS,
    LINK_SUGGESTION,
    LISTING_ROLES,
    OWNER_SETTLES,
    RUNS_EXAMINED,
    Caller,
    Entry,
    Kind,
    run_numbers,
)
from server.memory.store import change_requests as change_requests_store
from server.memory.store import curator as curator_store
from server.memory.store import decision_owners as decision_owners_store
from server.memory.store import learnings as learnings_store
from server.memory.store import lifecycle, receipt_reads
from server.memory.store import link_suggestions as suggestions_store
from server.memory.store import review_queue as review_queue_store
from server.memory.store import user_corrections as user_corrections_store
from server.memory.store import worklist as worklist_store
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.observability.consumer import INSPECTOR_CONSUMERS
from server.operations.base import grant_rank
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings.catalog import OP_BUDGETS_P99_MS, OP_SHAPE_BUDGETS_P99_MS
from server.tasks.app import questions as questions_app
from server.tasks.domain.session_runs import SESSION_RUN_ID_SQL
from server.tasks.store import questions as questions_store
from server.transport import mcp_op
from tests.unit._field_class_world import classed_world
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_decision_trust import (  # noqa: F401 — the fixtures
    _classed_record,
    _minute,
    records,
)
from tests.unit.test_decision_trust import reads as trust_reads  # noqa: F401 — the fixture

AT = datetime(2026, 1, 2, 3, 4, 5)
RANKING = "LIMIT {lim:UInt32} BY kind"
USAGE = "FROM loom.memory_usage_totals"
SERVED_SUM = "SELECT sum(served) AS served"
RUNS = "FROM loom.read_receipts"
DRAFTS = "FROM loom.learnings_queue FINAL"
# The citing rule and the two draft reads as the worklist imports them: every test runs
# with stand-ins in their place.
STALE_CITING = worklist_app.stale_citing
DRAFT_COUNT = learnings_store.open_drafts
DRAFT_ROWS = learnings_store.open_draft_rows
LEARNING_COUNT = learnings_store.open_learnings
LEARNING_ROWS = learnings_store.open_learning_rows
# The statement of the corrections that wait, which every test runs with a stand-in for.
WAITING_CORRECTIONS = corrections_store.waiting_corrections
CORRECTIONS = "FROM loom.corrections FINAL"


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _row(kind: str, n: int, *, total: int = 1, served: int = 0, **kw: Any) -> dict[str, Any]:
    """One row of the ranking statement, as ClickHouse answers it."""
    return {
        "kind": kind,
        "id": _id(n),
        "memory_key": f"k{n}",
        "namespace": "n",
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "version": 7,
        "redacted_at": None,
        "source_class": "agent",
        "sensitivity": "normal",
        "updated_at": AT,
        "verified_by": "",
        "verified_at": None,
        "served_count": served,
        "served_agents": 1 if served else 0,
        "last_served_at": AT if served else None,
        "total": total,
        **kw,
    }


def _ch(
    ranked: list[dict[str, Any]], *, usage: Any = (), served: int | None = None, runs: Any = ()
) -> RecordingCH:
    """The statements of one call. `served` is the namespace's served sum: the ranked
    rows' own counts when a test names none. `runs` are the run read's rows."""
    total = sum(r["served_count"] for r in ranked) if served is None else served
    return (
        RecordingCH()
        .on(RANKING, ranked)
        .on(USAGE, usage if callable(usage) else list(usage))
        .on(SERVED_SUM, [{"served": total}])
        .on(RUNS, runs if callable(runs) else list(runs))
    )


def _run(**kw: Any) -> NamespaceWorklistOutput:
    inp = NamespaceWorklistInput(org="o", namespace="n", **kw)
    return asyncio.run(namespace_worklist.handle_namespace_worklist(inp))


# The entry fields only an `upstream_changed` or a `names_replaced` entry fills.
NOT_UPSTREAM = {
    "user_id": None,
    "session_id": None,
    "upstream": None,
    "upstream_changed_rows": None,
    "upstream_dependents_flagged": None,
    "dependent_kind": None,
    "dependent_state": None,
    "replaced": None,
    "source_class": None,
}

# The order every answer keeps: what is served wrong first, then what waits unserved. A
# kind is added to the table at its place in this list.
FIXED_ORDER = [
    "conflict",
    "definition_dispute",
    "user_contradicted",
    "misleading_memory",
    "evidence_changed",
    "upstream_changed",
    "entity_suggestion",
    "stale_section",
    "stale_term",
    "skill_evidence_changed",
    "report",
    "answer_report",
    "stale_verification",
    "review",
    "discussion_decision",
    "decision_owner_inactive",
    "decision_orphaned",
    "decision_owner_unadmitted",
    "proposal",
    "link_suggestion",
    "change_request",
    "duplicate",
    "learning",
    "curator_draft",
    "live_operation",
    "skill_draft",
    "document_draft",
    "suite_draft",
    "extractor_audit_due",
    "channel_pending_notice",
    "channel_proposed",
    "observed_waiting",
    "accountable_person_needed",
    "acknowledgement_due",
    "declaration_due",
    "question",
    "correction",
    "labelled_output",
    "publication_requested",
    "publication_declined",
    "label_item_gone",
    "kept_person_inactive",
    "names_replaced",
]


def _kind(name: str, listing_role: str = "viewer") -> Kind:
    """A kind that is not a memory row, for a test to add to the table."""
    return Kind(
        kind=name,
        reason=f"Why a {name} waits.",
        settle_op="memory.verify",
        settle_role="writer",
        row=False,
        listing_role=listing_role,
    )


def _entry(kind: str, n: int) -> Entry:
    return Entry(
        kind=kind,
        target_kind="document",
        target_key=f"doc/{n}",
        agent="-",
        ref=f"ref-{n}",
        revision=n,
        state="open",
        label=f"Document {n}",
        waiting_since=AT,
    )


class _Lister:
    """A lister that records the limit of each call and answers `total` entries' worth:
    at most `limit` entries, or raises `error`."""

    # The namespaces a test's calls name.
    reach: tuple[tuple[str, str], ...] = (("o", "n"),)

    def __init__(self, kind: str, total: int = 3, error: Exception | None = None) -> None:
        self.kind, self.total, self.error = kind, total, error
        self.limits: list[int] = []
        self.callers: list[Caller] = []
        self.inside: list[bool] = []
        # Each read's namespace, read scope and whether it read sequentially.
        self.asked: list[tuple[str, str]] = []
        self.scopes: list[ReadFilters] = []
        self.sequential: list[bool] = []

    async def __call__(
        self, org: str, namespace: str, limit: int, caller: Caller
    ) -> tuple[int, bool, list[Entry]]:
        assert (org, namespace) in self.reach
        self.asked.append((org, namespace))
        self.scopes.append(request_scope())
        self.sequential.append(sequential_reads_var.get())
        self.limits.append(limit)
        self.callers.append(caller)
        self.inside.append(pg_validation._published.get() is not None)
        if self.error is not None:
            raise self.error
        return self.total, True, [_entry(self.kind, n) for n in range(min(limit, self.total))]


# The kinds of memory rows, which the ranking statement reads.
ROW_KINDS = tuple(k for k in KINDS if k.row)
ROWS = [k.kind for k in ROW_KINDS]


# The kinds of memory rows every reader lists: a test of the table's rules names its own
# kinds beside them.
READER_ROW_KINDS = tuple(k for k in ROW_KINDS if k.listing_role == "viewer")
READER_ROWS = [k.kind for k in READER_ROW_KINDS]


def _table(monkeypatch: pytest.MonkeyPatch, *kinds: Kind, **listers: _Lister) -> dict[str, _Lister]:
    """The kinds of memory rows every reader lists with `kinds` appended, each read by its
    lister: a test of the table's rules names its own kinds, whatever the table holds."""
    monkeypatch.setattr(worklist_app, "KINDS", (*READER_ROW_KINDS, *kinds))
    monkeypatch.setattr(worklist_app, "LISTERS", dict(listers))
    return listers


def _as(monkeypatch: pytest.MonkeyPatch, role: str, subject: str = "ann") -> None:
    """The call is made by a caller with `role` on the namespace."""

    async def caller(org: str, namespace: str) -> Caller:
        return Caller(role, subject)

    monkeypatch.setattr(namespace_worklist, "caller_on", caller)


@pytest.fixture(autouse=True)
def under_stewardship(monkeypatch: pytest.MonkeyPatch) -> list[StewardshipItem]:
    """The namespace's items as the stewardship derivation answers them: none until a
    test adds one."""
    items: list[StewardshipItem] = []

    async def attention(org: str, namespace: str, now: datetime) -> stewardship_app.Attention:
        assert (org, namespace) == ("o", "n")
        return stewardship_app.Attention(items=tuple(items))

    monkeypatch.setattr(stewardship_app, "attention", attention)
    return items


class _DisputeRead:
    """The namespace's dispute read as `memory.definitions.disputes` makes it: what a
    test sets, or `error` raised. `sequential` holds whether each call read its own
    writes."""

    def __init__(self) -> None:
        self.disputes: list[DefinitionDispute] = []
        self.capped = False
        self.unread_names: list[str] = []
        self.error: Exception | None = None
        self.sequential: list[bool] = []

    async def __call__(
        self, org: str, namespace: str, only: str | None
    ) -> MemoryDefinitionsDisputesOutput:
        # The whole namespace at every call: no name narrows the worklist's read.
        assert (org, namespace, only) == ("o", "n", None)
        self.sequential.append(sequential_reads_var.get())
        if self.error is not None:
            raise self.error
        return MemoryDefinitionsDisputesOutput(
            disputes=self.disputes,
            compared=2 * len(self.disputes),
            skipped=0,
            capped=self.capped,
            unread_names=self.unread_names,
        )


@pytest.fixture(autouse=True)
def no_labelled_outputs(monkeypatch: pytest.MonkeyPatch) -> None:
    """An org with no label set and no namespace that asks for review: the labelled
    outputs' lister reads nothing."""

    async def names(org: str) -> namespace_labels.ReviewNames:
        return namespace_labels.ReviewNames()

    monkeypatch.setattr(namespace_labels, "review_names", names)


@pytest.fixture(autouse=True)
def no_items_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """No label set of the org lost an item and nobody left its directory: the listers of
    the memories that read for nobody read nothing."""

    async def gone_in(org: str, shadow: str, limit: int) -> dict[int, datetime]:
        return {}

    async def departed_people(org: str) -> tuple[dict[str, datetime], bool]:
        return {}, False

    monkeypatch.setattr(items_gone.store, "gone_in", gone_in)
    monkeypatch.setattr(decision_owners_app, "departed_people", departed_people)


@pytest.fixture(autouse=True)
def disputed(monkeypatch: pytest.MonkeyPatch) -> _DisputeRead:
    """The namespace's disputed names: none until a test adds one."""
    read = _DisputeRead()
    monkeypatch.setattr(disputes_app, "disputes", read)
    return read


class _CitingRead:
    """The citing rule's answer as `stale_citing` gives it: the findings a test sets
    and whether its scan was cut, or `error` raised. `asked` holds each call."""

    def __init__(self) -> None:
        self.findings: list[curator_citing.CitingFinding] = []
        self.cut = False
        self.error: Exception | None = None
        self.asked: list[tuple[str, str, int]] = []
        self.inside: list[bool] = []

    async def __call__(
        self, org: str, namespace: str, cap: int
    ) -> tuple[list[curator_citing.CitingFinding], bool]:
        self.asked.append((org, namespace, cap))
        self.inside.append(pg_validation._published.get() is not None)
        if self.error is not None:
            raise self.error
        return list(self.findings), self.cut

    def finds(self, n: int, code: str = curator_codes.SOURCE_CHANGED) -> None:
        """Row `n` cites a document that reads `code`."""
        self.findings.append(
            curator_citing.CitingFinding(
                _id(n), code, f"document:kb://{n}.md", ("bot", "-", "-", f"k{n}"), 7, "n"
            )
        )


class _StaleMarks:
    """The namespace's open marks that alarm, oldest first, as the open-mark table
    answers them: none until a test adds one. `classes`: the class each live document
    stores, as the head read of a listed section's document answers it, beside the
    version and hash of its text."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.classes: dict[str, str] = {}

    async def head_columns(
        self, org: str, namespace: str, uris: list[str], columns: tuple[str, ...], **_: Any
    ) -> dict[str, dict[str, Any]]:
        return {
            u: {
                "source_uri": u,
                "version": 6,
                "superseded_at": None,
                "source_class": self.classes[u],
                "content_sha256": "5f" * 32,
            }
            for u in uris
            if u in self.classes
        }

    async def open_count(self, org: str, namespace: str, cap: int, **_: Any) -> int:
        return min(len(self.rows), cap)

    async def open_oldest(
        self, org: str, namespace: str, limit: int, **_: Any
    ) -> list[dict[str, Any]]:
        return self.rows[:limit]


@pytest.fixture(autouse=True)
def stale_marks(monkeypatch: pytest.MonkeyPatch) -> _StaleMarks:
    """The namespace's stale sections: none until a test adds one."""
    read = _StaleMarks()
    monkeypatch.setattr(knowledge_worklist.document_marks, "open_count", read.open_count)
    monkeypatch.setattr(knowledge_worklist.document_marks, "open_oldest", read.open_oldest)
    monkeypatch.setattr(knowledge_worklist.documents_repo, "head_columns", read.head_columns)
    return read


class _WaitingDrafts:
    """The namespace's agent drafts waiting for a person, oldest first, as the drafts
    table answers them: none until a test adds one. `open_drafts` is what a writer's
    stale sections are told of their documents' drafts."""

    def __init__(self) -> None:
        self.rows: list[OpenRow] = []
        self.open_drafts: dict[tuple[str, str], list[OpenDraft]] = {}
        self.asked: list[list[tuple[str, str]]] = []

    async def open_counts(self, org: str, namespaces: list[str], **_: Any) -> dict[str, OpenCounts]:
        assert (org, namespaces) == ("o", ["n"])
        return {"n": OpenCounts(len(self.rows), 0, AT)} if self.rows else {}

    async def open_rows(
        self, org: str, namespaces: list[str], *, limit: int, **_: Any
    ) -> list[OpenRow]:
        assert (org, namespaces) == ("o", ["n"])
        return self.rows[:limit]

    async def open_drafts_for(
        self, org: str, docs: list[tuple[str, str]], *, writer_namespaces: set[str]
    ) -> dict[tuple[str, str], list[OpenDraft]]:
        assert (org, writer_namespaces) == ("o", {"n"})
        self.asked.append(docs)
        return {d: self.open_drafts[d] for d in docs if d in self.open_drafts}


@pytest.fixture(autouse=True)
def waiting_drafts(monkeypatch: pytest.MonkeyPatch) -> _WaitingDrafts:
    """The namespace's agent drafts waiting for a person: none until a test adds one."""
    read = _WaitingDrafts()
    monkeypatch.setattr(knowledge_worklist.document_drafts, "open_counts", read.open_counts)
    monkeypatch.setattr(knowledge_worklist.document_drafts, "open_rows", read.open_rows)
    monkeypatch.setattr(knowledge_worklist.drafts, "open_drafts_for", read.open_drafts_for)
    return read


def _open_row(n: int) -> OpenRow:
    return OpenRow(
        namespace="n",
        source_uri=f"guides/{n}.md",
        draft_id=str(uuid.UUID(int=n)),
        agent="ci-bot",
        actor="process:ci-bot",
        session_id="s-1",
        base_revision=6,
        change_note="Says the new retry limit; the secret note stays out of the entry",
        created_at=AT + timedelta(minutes=n),
        bytes=900,
        live_bytes=600,
        clears=(("m-1", "k-1"),),
        keeps_open=(),
    )


@pytest.fixture(autouse=True)
def no_suggestions(monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespace's pending link and kind suggestions, as the suggestion store counts
    and pages them: none."""

    async def count(org: str, namespace: str, **_: Any) -> int:
        return 0

    async def page(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(suggestions_store, "pending_count", count)
    monkeypatch.setattr(suggestions_store, "pending_page", page)


@pytest.fixture(autouse=True)
def no_change_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespace's open change requests, as their store reads them: none."""

    async def page(org: str, namespace: str, **_: Any) -> change_requests_store.Window:
        return change_requests_store.Window([], None)

    monkeypatch.setattr(change_requests_store, "open_changes", page)


@pytest.fixture(autouse=True)
def answer_reports(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The labels of the namespace's assistant answers that wait as answer reports, as the
    feedback store counts and pages them: none until a test adds one."""
    rows: list[dict[str, Any]] = []

    async def count(org: str, namespace: str, **_: Any) -> int:
        return len(rows)

    async def page(org: str, namespace: str, *, limit: int, **_: Any) -> list[dict[str, Any]]:
        return rows[:limit]

    monkeypatch.setattr(feedback_store, "count_open_answer_reports", count)
    monkeypatch.setattr(feedback_store, "open_answer_reports", page)
    return rows


@pytest.fixture(autouse=True)
def contradicted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The namespace's user corrections that name a memory, as Q8 answers them: none
    until a test adds one."""
    rows: list[dict[str, Any]] = []

    async def read(org: str, namespace: str) -> list[dict[str, Any]]:
        assert (org, namespace) == ("o", "n")
        return list(rows)

    monkeypatch.setattr(user_corrections_store, "contradicted", read)
    return rows


@pytest.fixture(autouse=True)
def _nothing_misleading(monkeypatch: pytest.MonkeyPatch) -> None:
    """The clean-up report of a namespace whose agents reported no memory as misleading."""

    async def report(org: str, namespace: str, groups: Sequence[Group]) -> clean_up.Report:
        assert (org, namespace, groups) == ("o", "n", ("misleading",))
        return clean_up.Report(
            rows={"misleading": ()}, totals={"misleading": 0}, receipts_since=None, unread=()
        )

    monkeypatch.setattr(clean_up, "report", report)


def _contradiction(author: str, key: str = "policy/refunds", sha: str = "a" * 64) -> dict[str, Any]:
    """One author's corrections of the revision `sha` of `key`, as Q8 answers them."""
    return {
        "memory_key": key,
        "memory_sha256": sha,
        "author": author,
        "first_at": AT,
        "last_at": AT,
    }


async def _served_heads(
    org: str, namespace: str, said: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    """The served rows holding `said`: every key's live row is at the revision
    `_contradiction` names by default."""
    return [
        {"memory_key": key, "content_sha256": sha, "agent": "bot", "memory_id": _id(9)}
        for key, sha in said
        if sha == "a" * 64
    ]


@pytest.fixture(autouse=True)
def citing(monkeypatch: pytest.MonkeyPatch) -> _CitingRead:
    """The facts whose cited document changed or is gone: none until a test adds one."""
    read = _CitingRead()
    monkeypatch.setattr(worklist_app, "stale_citing", read)
    return read


def _draft(n: int, **over: Any) -> dict[str, Any]:
    """One open drafted answer as the queue holds it, proposed `n` seconds after `AT`."""
    row = {
        "candidate_id": _id(n),
        "memory_key": f"curator/gap/question-{n}",
        "agent": "curator",
        "proposed_at": AT + timedelta(seconds=n),
        # What a draft holds that no worklist answer may carry.
        "proposed_value": f"Drafted answer text {n}.",
        "rationale": f"Drafted rationale {n}.",
        "evidence": f"Drafted evidence pointer {n}.",
        "source_resource_id": f"gap-of-question-{n}",
    }
    return {**row, **over}


def _operation_draft(n: int, namespace: str = "n") -> dict[str, Any]:
    """One pending proposed live operation as the queue holds it, proposed `n` seconds
    after `AT`: its value names the live source and the operation, beside a statement no
    worklist answer may carry."""
    value = {
        "registration": f"{namespace}/events",
        "source_id": "src-1",
        "operation": {"id": f"proven_{n:012x}", "sql": "SELECT count() FROM db.events"},
        "runs": 12,
        "principals": 4,
        "window_days": 14,
    }
    return {
        "candidate_id": _id(n),
        "proposed_value": json.dumps(value),
        "proposed_at": AT + timedelta(seconds=n),
    }


def _learning(n: int, **over: Any) -> dict[str, Any]:
    """One pending candidate as the queue holds it, proposed `n` seconds after `AT`."""
    row = {
        "candidate_id": _id(n),
        "memory_key": f"team/fact-{n}",
        "agent": "",
        "source_kind": "memory_supporters",
        "proposed_at": AT + timedelta(seconds=n),
        # What a candidate holds that no worklist answer may carry.
        "proposed_value": f"Proposed fact text {n}.",
        "rationale": f"Proposed rationale {n}.",
    }
    return {**row, **over}


def _decision_key(n: int, origin: str = "meeting") -> review_queue_store.QueueKey:
    """One decision of the review queue's key page, from a meeting held `n` minutes after
    `AT`."""
    return review_queue_store.QueueKey(
        memory_key=f"decision:topic-{n}",
        memory_id=_id(n),
        doc_namespace="n",
        source_uri=f"meetings/{n}",
        origin=origin,
        item_time=(AT + timedelta(minutes=n)).replace(tzinfo=UTC),
        has_flags=False,
        caller_item=False,
        kinds=("unconfirmed",),
        agent=EXTRACTOR_AGENT,
    )


class _DraftReads:
    """The namespace's open drafts of `kind` as the two store reads answer them, the oldest
    proposed first: the rows a test sets, with the columns the statement selects for the
    kind. `counts` and `lists` hold the limit of each read."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.rows: list[dict[str, Any]] = []
        self.counts: list[int] = []
        self.lists: list[int] = []

    async def count(self, limit: int) -> int:
        self.counts.append(limit)
        return min(len(self.rows), limit)

    async def listed(self, limit: int) -> list[dict[str, Any]]:
        self.lists.append(limit)
        columns = OPEN_DRAFT_COLUMNS[self.kind].split(", ")
        names = ("candidate_id", *columns, "proposed_at")
        return [{name: row[name] for name in names} for row in self.rows[:limit]]


@pytest.fixture(autouse=True)
def drafts() -> _DraftReads:
    """The curator's drafted answers that wait for review: none until a test adds one."""
    return _DraftReads(CURATOR_DRAFT_KIND)


@pytest.fixture(autouse=True)
def operation_drafts() -> _DraftReads:
    """The proposed live operations that wait for review: none until a test adds one."""
    return _DraftReads(LIVE_OPERATION_DRAFT_KIND)


@pytest.fixture(autouse=True)
def open_draft_reads(
    monkeypatch: pytest.MonkeyPatch, drafts: _DraftReads, operation_drafts: _DraftReads
) -> None:
    """The store's two reads of the open drafts, each kind's answered by its own reads."""
    by_kind = {reads.kind: reads for reads in (drafts, operation_drafts)}

    async def count(org: str, namespace: str, kind: str, *, limit: int) -> int:
        assert (org, namespace) == ("o", "n")
        return await by_kind[kind].count(limit)

    async def listed(org: str, namespace: str, kind: str, *, limit: int) -> list[dict[str, Any]]:
        assert (org, namespace) == ("o", "n")
        return await by_kind[kind].listed(limit)

    monkeypatch.setattr(learnings_store, "open_drafts", count)
    monkeypatch.setattr(learnings_store, "open_draft_rows", listed)


class _LearningReads:
    """The namespace's pending candidates, as the two store reads answer them, the newest
    proposed first: the rows a test sets, but those of an excluded seeder. `counts` and
    `lists` hold the limit of each read, `excluded` the seeders each read left out."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.counts: list[int] = []
        self.lists: list[int] = []
        self.excluded: list[tuple[str, ...]] = []

    def _shown(self, org: str, namespace: str, excluded: Sequence[str]) -> list[dict[str, Any]]:
        assert (org, namespace) == ("o", "n")
        self.excluded.append(tuple(excluded))
        return [row for row in self.rows if row["source_kind"] not in excluded]

    async def count(self, org: str, namespace: str, *, excluded: Sequence[str], limit: int) -> int:
        self.counts.append(limit)
        return min(len(self._shown(org, namespace, excluded)), limit)

    async def listed(
        self, org: str, namespace: str, *, excluded: Sequence[str], limit: int
    ) -> list[dict[str, Any]]:
        self.lists.append(limit)
        # The statement selects these five columns and no text.
        names = ("candidate_id", "memory_key", "agent", "source_kind", "proposed_at")
        shown = self._shown(org, namespace, excluded)
        return [{name: row[name] for name in names} for row in shown[:limit]]


@pytest.fixture(autouse=True)
def pending_learnings(monkeypatch: pytest.MonkeyPatch) -> _LearningReads:
    """The seeders' candidates that wait for review: none until a test adds one."""
    reads = _LearningReads()
    monkeypatch.setattr(learnings_store, "open_learnings", reads.count)
    monkeypatch.setattr(learnings_store, "open_learning_rows", reads.listed)
    return reads


class _DecisionQueue:
    """The discussion decisions that wait, as the review queue's key page answers
    them, newest first: the keys a test sets. `filters` and `limits` hold each read's."""

    def __init__(self) -> None:
        self.keys: list[review_queue_store.QueueKey] = []
        self.filters: list[review_queue_store.QueueFilters] = []
        self.limits: list[int] = []
        self.aliases: list[tuple[str, ...]] = []
        self.ready = True

    async def fleet_ready(self) -> bool:
        return self.ready

    async def queue_keys(
        self,
        org: str,
        namespace: str,
        f: review_queue_store.QueueFilters,
        *,
        aliases: tuple[str, ...],
        after: Any,
        limit: int,
    ) -> review_queue_store.KeyPage:
        assert (org, namespace, after) == ("o", "n", None)
        self.filters.append(f)
        self.limits.append(limit)
        self.aliases.append(aliases)
        return review_queue_store.KeyPage(self.keys[: limit + 1], len(self.keys), 0)


@pytest.fixture(autouse=True)
def decision_queue(monkeypatch: pytest.MonkeyPatch) -> _DecisionQueue:
    """The discussion decisions no person confirmed: none until a test adds one."""
    queue = _DecisionQueue()
    monkeypatch.setattr(worklist_app, "review_fleet_ready", queue.fleet_ready)
    monkeypatch.setattr(review_queue_store, "queue_keys", queue.queue_keys)
    return queue


class _OwnersWhoLeft:
    """The open decisions of the namespace's owners who left, as the directory and the
    decision rows answer them: none until a test adds a count."""

    def __init__(self) -> None:
        self.counts: list[decision_owners_store.OwnerCount] = []
        self.names: dict[str, str] = {}
        # The class each named owner is read by; none for one a writer gave of a decision
        # written in Loom.
        self.classes: dict[str, str] = {}
        self.error: Exception | None = None

    async def inactive_keys(self, org: str) -> decision_owners_app.InactiveOwners:
        assert org == "o"
        if self.error is not None:
            raise self.error
        return decision_owners_app.InactiveOwners()

    async def count_by_owner(
        self, org: str, namespace: str | None, owners: Any, **_: Any
    ) -> list[decision_owners_store.OwnerCount]:
        assert (org, namespace) == ("o", "n")
        return self.counts

    async def quoted(
        self, org: str, namespace: str, counts: list[decision_owners_store.OwnerCount]
    ) -> dict[tuple[str, tuple[str, str, str]], decision_owners_app.QuotedOwner]:
        return {
            (c.oldest_key, c.oldest_writer): decision_owners_app.QuotedOwner(
                self.names[c.oldest_key], self.classes.get(c.oldest_key, "")
            )
            for c in counts
            if c.oldest_key in self.names
        }


def _left(person: int, open_count: int) -> decision_owners_store.OwnerCount:
    """The open decisions of the `person`th owner who left, the oldest said at `AT`."""
    return decision_owners_store.OwnerCount(
        "n",
        person,
        open_count,
        AT,
        f"decision:topic-{person}",
        f"id-{person}",
        ("bot", "-", "-"),
        "asserted",
    )


@pytest.fixture(autouse=True)
def owners_who_left(monkeypatch: pytest.MonkeyPatch) -> _OwnersWhoLeft:
    """No owner of an open decision left, until a test says one did."""
    held = _OwnersWhoLeft()
    monkeypatch.setattr(decision_owners_app, "inactive_keys", held.inactive_keys)
    monkeypatch.setattr(decision_owners_app.store, "count_by_owner", held.count_by_owner)
    monkeypatch.setattr(decision_owners_app, "_quoted_owners", held.quoted)
    return held


# The read the `captures` fixture stands in for, kept for a test that runs it.
REAL_VISIBLE_TO = worklist_app.capture_review.visible_to


class _Captures:
    """Whose captures the caller is shown beside every other proposal
    (`capture_review.visible_to`): None, all of them, until a test names an actor. `reads`
    counts the times it was read."""

    def __init__(self) -> None:
        self.visible_to: str | None = None
        self.reads = 0

    async def visible(self, org: str, namespace: str) -> str | None:
        self.reads += 1
        return self.visible_to


@pytest.fixture(autouse=True)
def captures(monkeypatch: pytest.MonkeyPatch) -> _Captures:
    """The caller is shown every capture, until a test says otherwise."""
    held = _Captures()
    monkeypatch.setattr(worklist_app.capture_review, "visible_to", held.visible)
    return held


class _ConflictCount:
    """The Review queue's count statement (`conflicts.count_review`): `open` is the open
    conflicts it answers, `asked` holds each call's scope and `visible_to`."""

    def __init__(self) -> None:
        self.open = 0
        self.asked: list[tuple[ReadFilters, str | None]] = []

    async def count_review(
        self, org: str, namespace: str, *, scope: ReadFilters, visible_to: str | None = None
    ) -> tuple[int, int, int]:
        assert (org, namespace) == ("o", "n")
        self.asked.append((scope, visible_to))
        return 0, 0, self.open


@pytest.fixture(autouse=True)
def conflict_count(monkeypatch: pytest.MonkeyPatch) -> _ConflictCount:
    """The namespace holds no open conflict, until a test says otherwise."""
    count = _ConflictCount()
    monkeypatch.setattr(worklist_app.conflicts_store, "count_review", count.count_review)
    return count


@pytest.fixture(autouse=True)
def skill_acts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The acts on the namespace's skills as the store answers them: none until a test
    adds one."""
    acts: list[dict[str, Any]] = []

    async def namespace_acts(org: str, namespaces: list[str]) -> list[dict[str, Any]]:
        # The addressed namespace alone, read after the caller's own save.
        assert (org, namespaces) == ("o", ["n"])
        assert sequential_reads_var.get()
        return sorted(acts, key=lambda r: (r["name"], r["seq"]))

    monkeypatch.setattr(skills_store, "namespace_acts", namespace_acts)
    return acts


@pytest.fixture(autouse=True)
def open_reports(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The namespace's open problem reports as the store answers them, oldest filed
    first: none until a test adds one."""
    rows: list[dict[str, Any]] = []

    async def open_counts(org: str, namespace: str) -> dict[str, Any]:
        assert (org, namespace) == ("o", "n")
        by_kind = [r["kind"] for r in rows]
        counts = {
            kind: by_kind.count(kind) for kind in ("missing", "incorrect", "outdated", "remove")
        }
        return {**counts, "oldest_at": min((r["created_at"] for r in rows), default=None)}

    async def list_reports(org: str, namespace: str, **kw: Any) -> ReportPage:
        assert (org, namespace, kw["oldest_first"]) == ("o", "n", True)
        return ReportPage(rows[: kw["limit"]])

    monkeypatch.setattr(reports_store, "open_counts", open_counts)
    monkeypatch.setattr(reports_store, "list_reports", list_reports)
    return rows


def _correction(n: int, **over: Any) -> dict[str, Any]:
    """One waiting correction as the statement answers it, last changed `n` seconds
    after `AT`."""
    row = {
        "correction_id": f"cor-{n:020x}-01",
        "plan_state": "",
        "plan_items": 0,
        "applied_items": 0,
        "updated_at": AT + timedelta(seconds=n),
        "interrupted": False,
    }
    return {**row, **over}


class _CorrectionReads:
    """The namespace's waiting corrections as the store answers them, the oldest change
    first: the rows a test sets, each with the whole count. `asked` holds the opener and
    the limit of each read."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.asked: list[tuple[str | None, int]] = []

    async def __call__(
        self, org: str, namespace: str, *, opened_by: str | None, limit: int
    ) -> list[dict[str, Any]]:
        assert (org, namespace) == ("o", "n")
        self.asked.append((opened_by, limit))
        return [{**row, "total": len(self.rows)} for row in self.rows[:limit]]


@pytest.fixture(autouse=True)
def corrections(monkeypatch: pytest.MonkeyPatch) -> _CorrectionReads:
    """The corrections that stopped or whose plan waits: none until a test adds one. A
    caller below admin is the principal `human:ann`."""
    reads = _CorrectionReads()
    monkeypatch.setattr(corrections_store, "waiting_corrections", reads)
    monkeypatch.setattr(knowledge_worklist, "acting_actor", lambda: "human:ann")
    return reads


@pytest.fixture(autouse=True)
def suites_with_drafts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The namespace's regression suites that hold a pending draft as the store answers
    them, the oldest draft first, each row with the whole count: none until a test adds
    one."""
    rows: list[dict[str, Any]] = []

    async def pending_suites(org: str, namespace: str, *, limit: int) -> list[dict[str, Any]]:
        assert (org, namespace) == ("o", "n")
        return [{**row, "total": len(rows)} for row in rows[:limit]]

    monkeypatch.setattr(suite_stores, "pending_suites", pending_suites)
    return rows


class _SlackSources:
    """The namespace's sources as the registry answers them and their sync states' detail
    by name: none until a test adds one, so no channel waits for its notice."""

    def __init__(self) -> None:
        self.rows: list[KnowledgeSource] = []
        self.details: dict[str, dict[str, Any]] = {}

    def proposed(self, name: str, *channels: str) -> None:
        """A Slack source whose propose item offered each of `channels` since `AT`."""
        offer = {"type": "propose", "include": ["*"], "exclude": []}
        self.rows.append(KnowledgeSource("o", "n", name, "slack", f"id-{name}", items=[offer]))
        since = AT.replace(tzinfo=UTC).isoformat()
        self.details[name] = {
            "slack_channels": {
                cid: {
                    "name": cid.lower(),
                    "follow": "proposed",
                    "origin": "propose",
                    "proposed_since": since,
                }
                for cid in channels
            }
        }

    def waiting(self, name: str, *channels: str) -> None:
        """A Slack source following channels, each of `channels` waiting since `AT`."""
        follow = {"type": "follow", "include": [], "exclude": []}
        self.rows.append(KnowledgeSource("o", "n", name, "slack", f"id-{name}", items=[follow]))
        since = AT.replace(tzinfo=UTC).isoformat()
        self.details[name] = {
            "slack_channels": {
                cid: {"name": cid.lower(), "follow": "pending_notice", "pending_since": since}
                for cid in channels
            }
        }

    async def list_sources(self, org: str, namespace: str) -> list[KnowledgeSource]:
        assert (org, namespace) == ("o", "n")
        return self.rows

    async def read_follow_states(
        self, org: str, namespace: str, names: dict[str, str]
    ) -> dict[str, dict[str, Any]]:
        assert (org, namespace) == ("o", "n")
        return {n: self.details[n] for n in names}


@pytest.fixture(autouse=True)
def slack_sources(monkeypatch: pytest.MonkeyPatch) -> _SlackSources:
    found = _SlackSources()
    monkeypatch.setattr(knowledge_worklist, "sources_store", found)
    monkeypatch.setattr(knowledge_worklist.slack_sources, "store", found)
    return found


class _ExtractorAudits:
    """The namespace's extractor versions whose links serve as leads, as the serving index
    answers them: none until a test adds one."""

    def __init__(self) -> None:
        self.due: list[link_audits.Due] = []

    async def due_versions(self, org: str, namespace: str) -> list[link_audits.Due]:
        assert (org, namespace) == ("o", "n")
        return list(self.due)


@pytest.fixture(autouse=True)
def extractor_audits(monkeypatch: pytest.MonkeyPatch) -> _ExtractorAudits:
    found = _ExtractorAudits()
    monkeypatch.setattr(link_audits, "due_versions", found.due_versions)
    return found


class _StoredRefs(NamedTuple):
    status: str
    refs: tuple[str, ...]
    updated_at: datetime


# The entry's last write, before any flag.
TERM_WRITTEN = AT - timedelta(days=9)


class _StaleTerms:
    """The namespace's vocabulary entries that store code refs and its ref rows that read
    renamed, changed or missing, as the two reads answer them: none until a test flags
    one. `reads` counts the calls of either read. The refs lie in `repo1`, which the
    caller reads, unless a test names another repository, such as `repo2`, which it reads
    only once added to `readable`."""

    def __init__(self) -> None:
        self.stored: dict[tuple[str, str], _StoredRefs] = {}
        self.rows: list[dict[str, Any]] = []
        self.reads = 0
        self.readable = {"repo1"}

    def flag(
        self,
        name: str,
        state: str,
        *,
        since: datetime = AT,
        status: str = "accepted",
        stored: bool = True,
        ref: str = "",
    ) -> None:
        """A row of `name`'s ref that reads `state` since `since`, its entry at `status`,
        and storing the ref unless `stored` is False."""
        declared = ref or f"repo1:src/{name}.py#{name}"
        held = self.stored.get(("entity_type", name), _StoredRefs(status, (), TERM_WRITTEN))
        refs = held.refs + ((declared,) if stored else ())
        self.stored["entity_type", name] = held._replace(refs=refs)
        self.rows.append(
            {
                "kind": "entity_type",
                "name": name,
                "declared": declared,
                "shown_state": state,
                "state_since": since,
            }
        )

    async def stored_refs(self, org: str, namespace: str, **_: Any) -> Any:
        assert (org, namespace) == ("o", "n")
        self.reads += 1
        return self.stored

    async def stale_rows(self, org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        assert (org, namespace) == ("o", "n")
        self.reads += 1
        return self.rows

    def by_id(self, org: str) -> dict[str, Any]:
        assert org == "o"
        return {rid: SimpleNamespace(name=f"acme/{rid}") for rid in ("repo1", "repo2")}

    async def readable_ids(self, org: str, ids: Iterable[str]) -> frozenset[str]:
        assert org == "o"
        return frozenset(ids) & self.readable


@pytest.fixture(autouse=True)
def entity_suggestions(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int, datetime]]:
    """Each entity kind with open suggestions, its count and its oldest's time: none until
    a test adds one."""
    kinds: list[tuple[str, int, datetime]] = []

    async def open_by_kind(org: str, namespace: str) -> list[tuple[str, int, datetime]]:
        assert (org, namespace) == ("o", "n")
        return kinds

    async def plain(*_: Any, **__: Any) -> bool:
        return False

    monkeypatch.setattr(entity_suggestions_app.entity_pairs, "open_by_kind", open_by_kind)
    monkeypatch.setattr(entity_suggestions_app.identity_app, "decisions_in_window", plain)
    return kinds


@pytest.fixture(autouse=True)
def stale_terms(monkeypatch: pytest.MonkeyPatch) -> _StaleTerms:
    """The namespace's possibly stale vocabulary terms: none until a test flags one."""
    found = _StaleTerms()
    monkeypatch.setattr(ontology_worklist.ontology_store, "stored_refs", found.stored_refs)
    monkeypatch.setattr(ontology_worklist.store, "stale_rows", found.stale_rows)
    monkeypatch.setattr(namespace_ontology, "repositories_by_id", found.by_id)
    monkeypatch.setattr(code_refs, "readable_repo_ids", found.readable_ids)
    return found


@pytest.fixture(autouse=True)
def open_questions(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The namespace's open questions for the caller or anyone, oldest first: none until a
    test adds one."""
    rows: list[dict[str, Any]] = []

    async def me(org: str) -> list[str]:
        return ["human:ann"]

    async def listed(
        org: str, namespace: str, me: list[str], *, limit: int, left: Any
    ) -> list[dict[str, Any]]:
        assert (org, namespace) == ("o", "n")
        return rows[:limit]

    monkeypatch.setattr(questions_app, "own_actor_spellings", me)
    monkeypatch.setattr(questions_store, "open_for_namespace", listed)
    return rows


ASSIGNED = datetime(2026, 1, 1, 9, tzinfo=UTC)
REVIEWED = datetime(2026, 2, 1, 9, tzinfo=UTC)
RAN_OUT = datetime(2026, 5, 2, 9, tzinfo=UTC)


def _steward_item(key: str, state: str | None, **over: Any) -> StewardshipItem:
    """An item as `stewardship.list` serves it, in `state`, whose steward can act."""
    fields: dict[str, Any] = {
        "target_kind": "memory",
        "target_key": key,
        "agent": "docs",
        "steward": "ana@example.com",
        "responsible": "ana@example.com",
        "review_every_days": 90,
        "assigned_by": "process:lead",
        "assigned_at": ASSIGNED,
        "state": state,
    }
    if state == "overdue":
        # Only a confirmed review that ran out makes an item overdue.
        fields |= {"last_review": _reviewed(), "next_review_at": RAN_OUT}
    return StewardshipItem(**{**fields, **over})


def _reviewed(result: str = "confirmed") -> StewardshipReview:
    return StewardshipReview(
        reviewed_by="human:ana@example.com",
        reviewed_at=REVIEWED,
        result=result,
        target_version=7,
        target_version_text="7",
    )


def _review_kind(out: NamespaceWorklistOutput) -> Any:
    return next(k for k in out.kinds if k.kind == "review")


def test_every_state_before_due_is_listed_and_due_and_current_are_not(
    monkeypatch: pytest.MonkeyPatch, under_stewardship: list[StewardshipItem]
) -> None:
    """Fails when a state before `due` is missing, or when `due`, `current` or an item
    whose stewardship ended is listed or counted."""
    # An admin lists every kind of the table.
    _as(monkeypatch, "admin")
    under_stewardship.extend(_steward_item(f"k/{s}", s) for s in stewardship_rules.STATES)
    under_stewardship.append(_steward_item("k/ended", None, review_every_days=0))
    _ch([]).install(monkeypatch)
    out = _run()
    waiting = [
        "missing",
        "never_reviewed",
        "out_of_date",
        "correction_requested",
        "needs_evidence",
        "overdue",
    ]
    assert [e.state for e in out.entries] == waiting
    review = _review_kind(out)
    assert (review.total, review.truncated, review.capped) == (len(waiting), False, False)
    assert out.not_listed == []
    # An entry names the item, its state and its steward, and nothing of its content.
    assert out.entries[1].model_dump() == {
        "kind": "review",
        "target_kind": "memory",
        "target_key": "k/never_reviewed",
        "agent": "docs",
        "ref": "",
        "revision": None,
        "state": "never_reviewed",
        "label": "k/never_reviewed",
        "waiting_since": ASSIGNED.replace(tzinfo=None),
        "steward": "ana@example.com",
        "responsible": "ana@example.com",
        "steward_problem": "",
    }
    # Counted without being listed, the kind keeps its whole count.
    out = _run(kinds=[])
    assert (_review_kind(out).total, out.entries) == (len(waiting), [])


def test_a_never_reviewed_target_waits_since_its_assignment(
    monkeypatch: pytest.MonkeyPatch, under_stewardship: list[StewardshipItem]
) -> None:
    """Fails when an entry waits since another time than the one its state names: the
    assignment with no review or no live item, the last review while that review asks
    for something or the content changed, and the end of a confirmed review."""
    under_stewardship.extend(
        [
            _steward_item("never", "never_reviewed"),
            # An unavailable item keeps its last review and waits since its assignment.
            _steward_item("gone", "missing", last_review=_reviewed()),
            _steward_item("edited", "out_of_date", last_review=_reviewed()),
            _steward_item(
                "wrong", "correction_requested", last_review=_reviewed("correction_requested")
            ),
            _steward_item("unproven", "needs_evidence", last_review=_reviewed("needs_evidence")),
            _steward_item("late", "overdue", last_review=_reviewed(), next_review_at=RAN_OUT),
        ]
    )
    _ch([]).install(monkeypatch)
    since = {e.target_key: e.waiting_since for e in _run().entries}
    assigned, reviewed, ran_out = (t.replace(tzinfo=None) for t in (ASSIGNED, REVIEWED, RAN_OUT))
    assert since == {
        "never": assigned,
        "gone": assigned,
        "edited": reviewed,
        "wrong": reviewed,
        "unproven": reviewed,
        "late": ran_out,
    }


def test_a_waiting_item_with_no_time_leaves_the_review_kind_unavailable(
    monkeypatch: pytest.MonkeyPatch, under_stewardship: list[StewardshipItem]
) -> None:
    """Fails when an entry is served with the time of the read as the time it waits
    since: an overdue item whose review names no end has no such time."""
    # An admin lists every kind of the table.
    _as(monkeypatch, "admin")
    under_stewardship.extend(
        [
            _steward_item("never", "never_reviewed"),
            _steward_item("late", "overdue", next_review_at=None),
        ]
    )
    _ch([_row("conflict", 1)]).install(monkeypatch)
    out = _run()
    assert out.entries == []
    assert [k.kind for k in out.kinds] == [
        "conflict",
        "definition_dispute",
        "user_contradicted",
        "misleading_memory",
        "evidence_changed",
        "upstream_changed",
        "entity_suggestion",
        "stale_section",
        "stale_term",
        "skill_evidence_changed",
        "report",
        "answer_report",
        "stale_verification",
        "discussion_decision",
        "decision_owner_inactive",
        "decision_orphaned",
        "decision_owner_unadmitted",
        "proposal",
        "link_suggestion",
        "change_request",
        "duplicate",
        "learning",
        "curator_draft",
        "live_operation",
        "skill_draft",
        "document_draft",
        "suite_draft",
        "extractor_audit_due",
        "channel_pending_notice",
        "channel_proposed",
        "observed_waiting",
        "accountable_person_needed",
        "acknowledgement_due",
        "declaration_due",
        "question",
        "correction",
        "labelled_output",
        "publication_requested",
        "publication_declined",
        "label_item_gone",
        "kept_person_inactive",
        "names_replaced",
    ]
    assert [n.model_dump() for n in out.not_listed] == [
        {
            "kind": "review",
            "cause": "unavailable",
            "listing_role": "viewer",
            "code": "INTERNAL_ERROR",
        }
    ]


def test_review_entries_keep_the_stewardship_lists_order(
    monkeypatch: pytest.MonkeyPatch, under_stewardship: list[StewardshipItem]
) -> None:
    """Fails when the entries are ordered or cut by another rule than the list's: an
    item whose steward has a problem first, then by state, then the earliest next
    review, then the address."""
    later = RAN_OUT + timedelta(days=3)
    under_stewardship.extend(
        [
            _steward_item("b/late", "overdue", next_review_at=later, last_review=_reviewed()),
            _steward_item("a/late", "overdue", next_review_at=RAN_OUT, last_review=_reviewed()),
            _steward_item("z/never", "never_reviewed"),
            # A memory and a document can share a key: the kind ends the order.
            _steward_item("a/never", "never_reviewed"),
            _steward_item("a/never", "never_reviewed", target_kind="document", agent="-"),
            _steward_item("c/late", "overdue", problem="steward_no_grant", responsible=""),
            _steward_item("d/soon", "due", problem="steward_revoked", responsible=""),
        ]
    )
    _ch([]).install(monkeypatch)
    out = _run(limit=100)
    listed = [(e.target_key, e.target_kind, e.agent) for e in out.entries]
    assert listed == [
        ("c/late", "memory", "docs"),
        ("a/never", "document", "-"),
        ("a/never", "memory", "docs"),
        ("z/never", "memory", "docs"),
        ("a/late", "memory", "docs"),
        ("b/late", "memory", "docs"),
    ]
    waits = [i for i in under_stewardship if i.state != "due"]
    assert listed == [
        (i.target_key, i.target_kind, i.agent)
        for i in sorted(waits, key=stewardship_app.listing_key)
    ]
    # The cut keeps the head of that order, and the count stays whole.
    cut = _run(limit=2)
    assert [(e.target_key, e.target_kind) for e in cut.entries] == [
        ("c/late", "memory"),
        ("a/never", "document"),
    ]
    assert (_review_kind(cut).total, _review_kind(cut).truncated) == (6, True)


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (OverloadedError("a memory changed while its state was read; retry"), "OVERLOADED"),
        (stewardship_app.Attention(too_large=True), "INTERNAL_ERROR"),
    ],
    ids=("a moved head", "a state read at its cap"),
)
def test_a_stewardship_read_that_raises_makes_the_review_kind_unavailable(
    monkeypatch: pytest.MonkeyPatch, failure: Any, code: str
) -> None:
    """Fails when the call fails, when another kind is lost, or when the kind answers a
    count for a namespace whose items were not all read."""
    # An admin lists every kind of the table.
    _as(monkeypatch, "admin")

    async def attention(org: str, namespace: str, now: datetime) -> stewardship_app.Attention:
        if isinstance(failure, Exception):
            raise failure
        assert isinstance(failure, stewardship_app.Attention)
        return failure

    monkeypatch.setattr(stewardship_app, "attention", attention)
    _ch([_row("conflict", 1, total=4), _row("proposal", 2)]).install(monkeypatch)
    with degradations.scoped():
        out = _run()
        noted = degradations.current()
    assert [(k.kind, k.total) for k in out.kinds] == [
        ("conflict", 4),
        ("definition_dispute", 0),
        ("user_contradicted", 0),
        ("misleading_memory", 0),
        ("evidence_changed", 0),
        ("upstream_changed", 0),
        ("entity_suggestion", 0),
        ("stale_section", 0),
        ("stale_term", 0),
        ("skill_evidence_changed", 0),
        ("report", 0),
        ("answer_report", 0),
        ("stale_verification", 0),
        ("discussion_decision", 0),
        ("decision_owner_inactive", 0),
        ("decision_orphaned", 0),
        ("decision_owner_unadmitted", 0),
        ("proposal", 1),
        ("link_suggestion", 0),
        ("change_request", 0),
        ("duplicate", 0),
        ("learning", 0),
        ("curator_draft", 0),
        ("live_operation", 0),
        ("skill_draft", 0),
        ("document_draft", 0),
        ("suite_draft", 0),
        ("extractor_audit_due", 0),
        ("channel_pending_notice", 0),
        ("channel_proposed", 0),
        ("observed_waiting", 0),
        ("accountable_person_needed", 0),
        ("acknowledgement_due", 0),
        ("declaration_due", 0),
        ("question", 0),
        ("correction", 0),
        ("labelled_output", 0),
        ("publication_requested", 0),
        ("publication_declined", 0),
        ("label_item_gone", 0),
        ("kept_person_inactive", 0),
        ("names_replaced", 0),
    ]
    assert [i.kind for i in out.items] == ["conflict", "proposal"]
    assert [n.model_dump() for n in out.not_listed] == [
        {"kind": "review", "cause": "unavailable", "listing_role": "viewer", "code": code}
    ]
    assert out.entries == []
    assert noted == ["namespace.worklist: kind_unavailable (review)"]


# The version of a definition written at `AT`, in the nanoseconds a memory version holds.
WRITTEN = int((AT - datetime(1970, 1, 1)).total_seconds()) * 10**9
# What a claim holds that an entry never repeats.
CLAIM_TEXT = ("definition/held-", "claim-id-", "sha-of-", "Written Term ", "Alias Of ", "Body of ")


def _claim(n: int, version: int = WRITTEN, source_class: str = "asserted") -> DefinitionClaim:
    return DefinitionClaim(
        memory_key=f"definition/held-{n}",
        memory_id=f"claim-id-{n}",
        version=version,
        content_sha256=f"sha-of-{n}",
        term=f"Written Term {n}",
        aliases=[f"Alias Of {n}"],
        body=f"Body of {n}",
        applies_to={"team": f"team-{n}"},
        source_class=source_class,
    )


def _dispute(
    *names: str,
    state: str = "suspected",
    versions: tuple[int, ...] = (),
    classes: tuple[str, ...] = (),
) -> Any:
    """A dispute as the read serves it, its definitions written in Loom unless `classes`
    names the class of each. Built without validation, so a state a later build adds can
    be served."""
    stamps = versions or (WRITTEN,) * (len(classes) or 2)
    held = classes or ("asserted",) * len(stamps)
    claims = [_claim(n, v, c) for n, (v, c) in enumerate(zip(stamps, held, strict=True))]
    return DefinitionDispute.model_construct(
        names=list(names), claims=claims, state=state, exceptions=[]
    )


def _dispute_kind(out: NamespaceWorklistOutput) -> Any:
    return next(k for k in out.kinds if k.kind == "definition_dispute")


def test_every_dispute_state_is_listed_except_the_two_that_let_both_stand(
    monkeypatch: pytest.MonkeyPatch, disputed: _DisputeRead
) -> None:
    """Fails when `alternatives` or `allowed` is listed, or when any other state, one
    added later included, is dropped."""
    assert BOTH_STAND == {ALTERNATIVES, ALLOWED}
    # `confirmed` records a disagreement, so it waits; `escalated` is no state yet.
    states = [*get_args(State), "escalated"]
    disputed.disputes = [_dispute(f"name-{s}", state=s) for s in states]
    _ch([]).install(monkeypatch)
    out = _run()
    waiting = [s for s in states if s not in ("alternatives", "allowed")]
    assert waiting == ["suspected", "confirmed", "escalated"]
    assert [(e.kind, e.target_key, e.state) for e in out.entries] == [
        ("definition_dispute", f"name-{s}", s) for s in waiting
    ]
    kind = _dispute_kind(out)
    assert (kind.total, kind.truncated, kind.capped) == (len(waiting), False, False)
    # The caller's own revision is compared: the read is made after its writes.
    assert disputed.sequential == [True]


@pytest.mark.parametrize(
    ("capped", "unread"),
    [(True, []), (False, ["metric"])],
    ids=("definitions past the cap", "names whose text was not read"),
)
def test_a_capped_dispute_read_marks_the_kind_capped(
    monkeypatch: pytest.MonkeyPatch, disputed: _DisputeRead, capped: bool, unread: list[str]
) -> None:
    """Fails when a read that did not compare every definition answers an exact total."""
    disputed.disputes = [_dispute("churn")]
    _ch([]).install(monkeypatch)
    assert _dispute_kind(_run()).capped is False
    disputed.capped, disputed.unread_names = capped, unread
    kind = _dispute_kind(_run())
    assert (kind.total, kind.capped) == (1, True)
    # A count-only call reads the same and answers the same floor.
    out = _run(kinds=[])
    assert (_dispute_kind(out).total, _dispute_kind(out).capped, out.entries) == (1, True, [])


def test_a_dispute_entry_names_the_names_and_state_and_holds_no_claim(
    monkeypatch: pytest.MonkeyPatch, disputed: _DisputeRead
) -> None:
    """Fails when the entry's JSON holds a claim's key, id, hash, body, alias or term
    as written, or when `ref` is not empty."""
    disputed.disputes = [_dispute("arr", "revenue")]
    _ch([]).install(monkeypatch)
    (entry,) = _run().entries
    assert entry.model_dump() == {
        "kind": "definition_dispute",
        "target_kind": "definition",
        "target_key": "arr",
        "agent": "-",
        "ref": "",
        "revision": None,
        "state": "suspected",
        "label": "arr, revenue",
        "waiting_since": AT,
        # A definition is no target of stewardship.
        "steward": "",
        "responsible": "",
        "steward_problem": "",
    }
    served = entry.model_dump_json()
    assert not [text for text in (*CLAIM_TEXT, "team-") if text in served]


@pytest.mark.parametrize(
    ("classes", "named"),
    [
        (("asserted", "derived"), None),
        (("asserted", "external"), "external"),
        (("external", "asserted", "imported"), "imported"),
        # A class this build does not know is read as copied text.
        (("asserted", "mirrored"), "imported"),
    ],
)
def test_a_dispute_over_a_copied_definition_names_its_class_and_is_fenced_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    disputed: _DisputeRead,
    classes: tuple[str, ...],
    named: str | None,
) -> None:
    """The label joins the names the dispute's definitions hold. Fails when the entry of
    a dispute that holds a definition copied from outside Loom names no class or a weaker
    one than its strictest, when the fence an MCP answer passes through leaves that label
    as it is or changes the name `memory.definitions.disputes` takes (`target_key`), or
    when a dispute whose definitions were all written in Loom names a class or is fenced."""
    from server.memory.domain.prompt_fence import fence_untrusted

    disputed.disputes = [_dispute("arr", "revenue", classes=classes)]
    _ch([]).install(monkeypatch)
    out = _run()
    (entry,) = out.entries
    assert (entry.kind, entry.label, entry.source_class) == (
        "definition_dispute",
        "arr, revenue",
        named,
    )
    served = out.model_dump(mode="json")
    fenced, count = fence_untrusted(served, "0a1b2c3d")
    if named is None:
        assert "source_class" not in served["entries"][0]
        assert (fenced, count) == (served, 0)
        return
    assert count == 1
    assert fenced["entries"] == [
        served["entries"][0]
        | {"label": "<<data label 0a1b2c3d>>\narr, revenue\n<</data 0a1b2c3d>>"}
    ]
    # The address is served exactly as stored: the dispute's first name, and no id.
    assert (fenced["entries"][0]["target_key"], fenced["entries"][0]["ref"]) == ("arr", "")


def test_a_dispute_label_is_cut_at_120_characters(
    monkeypatch: pytest.MonkeyPatch, disputed: _DisputeRead
) -> None:
    names = [f"name-{n:02d}-{'x' * 20}" for n in range(6)]
    whole = ", ".join(names)
    assert len(whole) > 120
    exact = "y" * 120
    disputed.disputes = [_dispute(*names), _dispute(exact)]
    _ch([]).install(monkeypatch)
    cut, kept = _run().entries
    assert (len(cut.label), cut.label) == (120, whole[:119] + "…")
    # The address is the first name whole, whatever the label shows.
    assert cut.target_key == names[0]
    assert kept.label == exact


def test_a_dispute_waits_since_its_newest_definition_was_written(
    monkeypatch: pytest.MonkeyPatch, disputed: _DisputeRead
) -> None:
    hour = 3600 * 10**9
    disputed.disputes = [_dispute("churn", versions=(WRITTEN, WRITTEN + 2 * hour, WRITTEN + hour))]
    _ch([]).install(monkeypatch)
    (entry,) = _run().entries
    assert entry.waiting_since == AT + timedelta(hours=2)


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (BackendUnavailableError("the store is away"), "BACKEND_UNAVAILABLE"),
        (RuntimeError("text of a definition"), "INTERNAL_ERROR"),
    ],
    ids=("a refused read", "a failed read"),
)
def test_a_dispute_read_that_raises_makes_the_kind_unavailable_and_the_rest_answer(
    monkeypatch: pytest.MonkeyPatch, disputed: _DisputeRead, failure: Exception, code: str
) -> None:
    """Fails when the call fails, when another kind is lost, or when an unread namespace
    is served as holding no disputed name."""
    _as(monkeypatch, "admin")
    disputed.error = failure
    _ch([_row("conflict", 1, total=4)]).install(monkeypatch)
    with degradations.scoped():
        out = _run()
        noted = degradations.current()
    assert [(k.kind, k.total) for k in out.kinds] == [
        ("conflict", 4),
        ("user_contradicted", 0),
        ("misleading_memory", 0),
        ("evidence_changed", 0),
        ("upstream_changed", 0),
        ("entity_suggestion", 0),
        ("stale_section", 0),
        ("stale_term", 0),
        ("skill_evidence_changed", 0),
        ("report", 0),
        ("answer_report", 0),
        ("stale_verification", 0),
        ("review", 0),
        ("discussion_decision", 0),
        ("decision_owner_inactive", 0),
        ("decision_orphaned", 0),
        ("decision_owner_unadmitted", 0),
        ("proposal", 0),
        ("link_suggestion", 0),
        ("change_request", 0),
        ("duplicate", 0),
        ("learning", 0),
        ("curator_draft", 0),
        ("live_operation", 0),
        ("skill_draft", 0),
        ("document_draft", 0),
        ("suite_draft", 0),
        ("extractor_audit_due", 0),
        ("channel_pending_notice", 0),
        ("channel_proposed", 0),
        ("observed_waiting", 0),
        ("accountable_person_needed", 0),
        ("acknowledgement_due", 0),
        ("declaration_due", 0),
        ("question", 0),
        ("correction", 0),
        ("labelled_output", 0),
        ("publication_requested", 0),
        ("publication_declined", 0),
        ("label_item_gone", 0),
        ("kept_person_inactive", 0),
        ("names_replaced", 0),
    ]
    assert [n.model_dump() for n in out.not_listed] == [
        {
            "kind": "definition_dispute",
            "cause": "unavailable",
            "listing_role": "viewer",
            "code": code,
        }
    ]
    assert out.entries == []
    assert noted == ["namespace.worklist: kind_unavailable (definition_dispute)"]


SAVED = datetime(2026, 3, 1, 9)


def _act(
    name: str, seq: int, act: str, revision: int, *, days: int = 0, sha: str | None = None
) -> dict[str, Any]:
    """One act on a skill of the namespace, as the listing's read answers it."""
    return {
        "namespace": "n",
        "name": name,
        "seq": seq,
        "act": act,
        "revision": revision,
        "content_sha256": f"sha-{name}-{revision}" if sha is None else sha,
        "description": f"Description of {name}",
        "listed": 1,
        "actor": "human:author@example.com",
        "source_class": "asserted",
        "at": SAVED + timedelta(days=days),
    }


def _skill_kind(out: NamespaceWorklistOutput) -> Any:
    return next(k for k in out.kinds if k.kind == "skill_draft")


def test_the_skill_lister_lists_what_a_writer_lists_with_an_open_draft(
    monkeypatch: pytest.MonkeyPatch, skill_acts: list[dict[str, Any]]
) -> None:
    """Fails when a skill whose latest revision is published, rejected or superseded, or
    a deleted skill, is an entry, or when the lister folds the acts by a rule other than
    the listing's."""
    skill_acts.extend(
        [
            # The latest revision is a draft, over a published one.
            _act("drafted", 1, "save", 1),
            _act("drafted", 2, "publish", 1),
            _act("drafted", 3, "save", 2, days=1),
            _act("published", 1, "save", 1),
            _act("published", 2, "publish", 1),
            _act("rejected", 1, "save", 1),
            _act("rejected", 2, "reject", 1),
            # Revision 1 is superseded and revision 2 is served: no draft.
            _act("superseded", 1, "save", 1),
            _act("superseded", 2, "publish", 1),
            _act("superseded", 3, "save", 2),
            _act("superseded", 4, "publish", 2),
            # Every revision is void.
            _act("deleted", 1, "save", 1),
            _act("deleted", 2, "delete", 1, sha=""),
        ]
    )
    asked: list[tuple[str, str, bool]] = []

    def listed_row(namespace: str, name: str, rows: Any, *, writer: bool) -> Any:
        asked.append((namespace, name, writer))
        return skills_app.listed_row(namespace, name, rows, writer=writer)

    monkeypatch.setattr(skill_worklist, "listed_row", listed_row)
    _as(monkeypatch, "writer")
    _ch([]).install(monkeypatch)
    out = _run()
    assert [(e.target_key, e.revision) for e in out.entries] == [("drafted", 2)]
    kind = _skill_kind(out)
    assert (kind.total, kind.truncated, kind.capped) == (1, False, False)
    # Each skill is taken as a writer of the addressed namespace lists it.
    assert sorted(asked) == [
        ("n", name, True) for name in ("deleted", "drafted", "published", "rejected", "superseded")
    ]
    # The listing's rule decides alone: a skill it does not list is no entry.
    monkeypatch.setattr(skill_worklist, "listed_row", lambda *a, **kw: None)
    out = _run()
    assert (_skill_kind(out).total, out.entries) == (0, [])


def test_a_skill_draft_entry_carries_no_file_text_description_author_or_hash(
    monkeypatch: pytest.MonkeyPatch, skill_acts: list[dict[str, Any]]
) -> None:
    skill_acts.extend([_act("deploy-notes", 1, "save", 1), _act("deploy-notes", 2, "save", 2)])
    _as(monkeypatch, "admin")
    _ch([]).install(monkeypatch)
    (entry,) = _run().entries
    assert entry.model_dump() == {
        "kind": "skill_draft",
        "target_kind": "skill",
        "target_key": "deploy-notes",
        "agent": "-",
        "ref": "deploy-notes",
        "revision": 2,
        "state": "draft",
        "label": "deploy-notes",
        "waiting_since": SAVED,
        # A skill is no target of stewardship.
        "steward": "",
        "responsible": "",
        "steward_problem": "",
    }
    served = entry.model_dump_json()
    assert not [t for t in ("Description of", "author@example.com", "sha-") if t in served]


def test_document_draft_entries_hold_no_text(
    monkeypatch: pytest.MonkeyPatch, waiting_drafts: _WaitingDrafts
) -> None:
    """Fails when a document draft's entry carries its author, its change note or its
    size, does not name the draft and the revision it builds on, or is listed to a
    caller below writer."""
    waiting_drafts.rows = [_open_row(1), _open_row(2)]
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "writer")
    out = _run()
    drafted = [e for e in out.entries if e.kind == "document_draft"]
    assert [e.model_dump() for e in drafted] == [
        {
            "kind": "document_draft",
            "target_kind": "document",
            "target_key": f"guides/{n}.md",
            "agent": "-",
            "ref": str(uuid.UUID(int=n)),
            "revision": 6,
            "state": "open",
            "label": f"guides/{n}.md",
            "waiting_since": AT + timedelta(minutes=n),
            "steward": "",
            "responsible": "",
            "steward_problem": "",
        }
        for n in (1, 2)
    ]
    served = "".join(e.model_dump_json() for e in drafted)
    assert not [t for t in ("ci-bot", "secret note", "900", "s-1") if t in served]
    assert next(k for k in out.kinds if k.kind == "document_draft").total == 2
    _as(monkeypatch, "viewer")
    out = _run()
    assert all(e.kind != "document_draft" for e in out.entries)
    assert "document_draft" in [n.kind for n in out.not_listed]


def test_a_count_only_call_counts_the_kinds_it_names_and_reads_nothing_else(
    monkeypatch: pytest.MonkeyPatch, waiting_drafts: _WaitingDrafts, citing: _CitingRead
) -> None:
    """Fails when a count-only call answers another kind, lists an entry, or reads the
    citing rule, a statement (the ranking, the served sum) or another kind's lister: the
    Review queue badge would run the whole worklist once a minute per tab."""
    waiting_drafts.rows = [_open_row(1), _open_row(2)]
    ch = RecordingCH().install(monkeypatch)  # no route: any statement fails the call
    _as(monkeypatch, "writer")
    out = _run(kinds=["document_draft"], count_only=True)
    assert [(k.kind, k.total) for k in out.kinds] == [("document_draft", 2)]
    assert (out.items, out.entries, out.not_listed, out.served_total) == ([], [], [], 0)
    assert (citing.asked, ch.calls) == ([], [])
    _as(monkeypatch, "viewer")
    out = _run(kinds=["document_draft"], count_only=True)
    assert out.kinds == [] and [n.kind for n in out.not_listed] == ["document_draft"]


def test_a_fresh_count_reads_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch, waiting_drafts: _WaitingDrafts
) -> None:
    """Fails when `fresh` leaves a count's reads plain, or a plain call reads sequentially:
    the Review queue's count after its own decision could come from a replica that has not
    seen it, and every other count would pay the Keeper round-trip."""
    seen: list[bool] = []
    open_counts = waiting_drafts.open_counts

    async def counts(*args: Any, **kwargs: Any) -> dict[str, OpenCounts]:
        seen.append(sequential_reads_var.get())
        return await open_counts(*args, **kwargs)

    monkeypatch.setattr(knowledge_worklist.document_drafts, "open_counts", counts)
    RecordingCH().install(monkeypatch)
    _as(monkeypatch, "writer")
    _run(kinds=["document_draft"], count_only=True)
    _run(kinds=["document_draft"], count_only=True, fresh=True)
    assert seen == [False, True]


def test_a_stale_section_names_its_documents_open_drafts_to_a_writer_only(
    monkeypatch: pytest.MonkeyPatch, stale_marks: _StaleMarks, waiting_drafts: _WaitingDrafts
) -> None:
    """Fails when a writer's stale section does not carry the open drafts of its
    document with the sections each clears, another reader's carries any, or an entry
    of another kind carries the field at all; or when the entry, whose label spells the
    path its mark stored, does not name `imported` to either reader."""
    stale_marks.rows = [
        {
            "source_uri": "guides/1.md",
            "mark_id": "m-1",
            "worst_state": "changed",
            "section_key": "k",
            "section_path": ["Retries"],
            "since": AT,
        }
    ]
    waiting = OpenDraft(
        namespace="n",
        source_uri="guides/1.md",
        draft_id=str(uuid.UUID(int=1)),
        author="process:ci-bot",
        drafted_from="",
        session_id="s-1",
        age_s=7200,
        base_revision=6,
        change_note="Says the new retry limit",
        bytes_delta=312,
        clears=(("m-1", "Retries"),),
    )
    waiting_drafts.open_drafts = {("n", "guides/1.md"): [waiting]}
    stale_marks.classes = {"guides/1.md": "external"}
    monkeypatch.setattr(knowledge_worklist.document_parses, "section_index", _no_index)
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "writer")
    (stale,) = [e for e in _run().entries if e.kind == "stale_section"]
    assert (stale.label, stale.source_class) == ("Retries", "imported")
    assert [d.model_dump() for d in stale.open_drafts or []] == [
        {
            "draft_id": str(uuid.UUID(int=1)),
            "author": "process:ci-bot",
            "author_kind": "agent",
            "age_s": 7200,
            "clears_marks": ["Retries"],
            "change_note": "Says the new retry limit",
            "base_revision": 6,
            "bytes_delta": 312,
            "drafted_from": "",
        }
    ]
    assert waiting_drafts.asked == [[("n", "guides/1.md")]]
    _as(monkeypatch, "viewer")
    (stale,) = [e for e in _run().entries if e.kind == "stale_section"]
    assert stale.model_dump()["open_drafts"] is None
    assert (stale.label, stale.source_class) == ("Retries", "imported")
    assert waiting_drafts.asked == [[("n", "guides/1.md")]]
    # Another kind's entry pays no tokens for the field.
    entry = stale.model_copy(update={"kind": "report"})
    assert "open_drafts" not in entry.model_dump()


async def _no_index(org: str, keys: list[tuple[str, str]]) -> dict[tuple[str, str], Any]:
    return {}


def test_a_stale_sections_label_masks_the_values_of_a_class_the_request_does_not_read(
    monkeypatch: pytest.MonkeyPatch, stale_marks: _StaleMarks, waiting_drafts: _WaitingDrafts
) -> None:
    """Fails when the label of a stale section, which spells its document's headings,
    or the change note or a cleared section of any of its open drafts, holds a value of
    a field class the request does not read; when a request that reads the class is
    served them masked; when the label of a mark on the whole document is changed, or
    an open draft of that document fails the call or keeps a value in its note; or when
    field classes that cannot be read serve a heading, in a label that fills
    `LABEL_CHARS` too, or fail the call: each text then reads `masked` whole and
    `degraded` says so."""

    def mark(n: int, key: str, *path: str) -> dict[str, Any]:
        return {
            "source_uri": f"guides/{n}.md",
            "mark_id": f"m-{n}",
            "worst_state": "changed",
            "section_key": key,
            "section_path": list(path),
            "since": AT,
        }

    # The third address fills LABEL_CHARS and holds no value.
    filled, whole = "a" * knowledge_worklist.LABEL_CHARS, knowledge_worklist.WHOLE_DOCUMENT
    stale_marks.rows = [mark(1, "k", "Plans", "ACME-7 renewal"), mark(2, ""), mark(3, "k", filled)]
    monkeypatch.setattr(knowledge_worklist.document_parses, "section_index", _no_index)
    world = classed_world(
        monkeypatch, [Declaration("n", "customer", "customer_id", "facet:plans/customer")]
    )
    world.value("guides/1.md", "ACME-7", ns="n")
    world.value("guides/2.md", "ACME-9", ns="n")
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "viewer")

    def labels() -> list[str]:
        return [e.label for e in _run().entries if e.kind == "stale_section"]

    assert labels() == ["Plans > masked renewal", whole, filled]
    assert world.counted == [("customer_id", "outline", 1)]
    world.held["n"] = Held(False, frozenset({"customer_id"}))
    assert labels() == ["Plans > ACME-7 renewal", whole, filled]

    def draft(n: int, doc: int, note: str, *clears: tuple[str, str]) -> OpenDraft:
        return OpenDraft(
            namespace="n",
            source_uri=f"guides/{doc}.md",
            draft_id=str(uuid.UUID(int=n)),
            author="process:ci-bot",
            drafted_from="",
            session_id="s-1",
            age_s=7200,
            base_revision=6,
            change_note=note,
            bytes_delta=312,
            clears=clears,
        )

    # A writer is served each document's open drafts, masked the same way: two of the
    # first document, one of which clears two sections, and one of the second, whose
    # mark is on the whole document.
    renewal, terms = ("m-1", "Plans > ACME-7 renewal"), ("m-4", "Plans > ACME-7 terms")
    waiting_drafts.open_drafts = {
        ("n", "guides/1.md"): [
            draft(1, 1, "Renames the ACME-7 plan", renewal, terms),
            draft(2, 1, "Drops the ACME-7 tier", renewal),
        ],
        ("n", "guides/2.md"): [draft(3, 2, "Adds the ACME-9 plan")],
    }
    _as(monkeypatch, "writer")

    def drafts() -> list[list[tuple[str, list[str]]]]:
        return [
            [(d.change_note, d.clears_marks) for d in e.open_drafts or []]
            for e in _run().entries
            if e.kind == "stale_section"
        ]

    assert drafts() == [
        [
            ("Renames the ACME-7 plan", ["Plans > ACME-7 renewal", "Plans > ACME-7 terms"]),
            ("Drops the ACME-7 tier", ["Plans > ACME-7 renewal"]),
        ],
        [("Adds the ACME-9 plan", [])],
        [],
    ]
    del world.held["n"]
    assert drafts() == [
        [
            ("Renames the masked plan", ["Plans > masked renewal", "Plans > masked terms"]),
            ("Drops the masked tier", ["Plans > masked renewal"]),
        ],
        [("Adds the masked plan", [])],
        [],
    ]
    assert labels() == ["Plans > masked renewal", whole, filled]

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    with degradations.scoped():
        found, noted = (labels(), drafts()), degradations.current()
    assert found == (
        ["masked", whole, "masked"],
        [[("masked", ["masked", "masked"]), ("masked", ["masked"])], [("masked", [])], []],
    )
    assert noted == ["namespace.worklist: field_classes_unread (field_classes_unavailable)"]


@pytest.mark.parametrize(
    "stored",
    [
        pytest.param("ACME\u00a0Corp", id="no-break space"),
        pytest.param("ACME  Corp", id="run of spaces"),
        pytest.param("ACME\tCorp", id="tab"),
        pytest.param(
            "\uff21\uff23\uff2d\uff25\u00a0Corp", id="full-width letters and a no-break space"
        ),
    ],
)
def test_a_stale_sections_label_masks_a_value_as_a_cleaned_heading_spells_it(
    monkeypatch: pytest.MonkeyPatch, stale_marks: _StaleMarks, stored: str
) -> None:
    """A section path holds headings as the splitter cleans them, each run of whitespace
    one space. Fails when a mask does not find that form of a value of a field class the
    request does not read in the label of a stale section, whole or as the part of it a
    label that fills `LABEL_CHARS` ends with, when a label is not counted once, or when a
    request that reads the class is served one masked."""
    path = detect_sections(f"# Plans\n\n## {stored} renewal\n\nText.\n")[-1].path
    form = " ".join(stored.split())
    heading = f"{form} renewal"
    assert path == ("Plans", heading) and stored not in heading
    # The second address is cut inside the form, two characters short of its end.
    filler = "a" * (knowledge_worklist.LABEL_CHARS - len(f"Plans >  {form[:-2]}"))
    stale_marks.rows = [
        {
            "source_uri": "guides/1.md",
            "mark_id": f"m-{n}",
            "worst_state": "changed",
            "section_key": "k",
            "section_path": ["Plans", title],
            "since": AT,
        }
        for n, title in enumerate((heading, f"{filler} {heading}"), 1)
    ]
    monkeypatch.setattr(knowledge_worklist.document_parses, "section_index", _no_index)
    world = classed_world(
        monkeypatch, [Declaration("n", "customer", "customer_id", "facet:plans/customer")]
    )
    world.value("guides/1.md", stored, ns="n")
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "viewer")

    def labels() -> list[str]:
        return [e.label for e in _run().entries if e.kind == "stale_section"]

    assert labels() == ["Plans > masked renewal", f"Plans > {filler} masked"]
    # The cut label and the whole one are masked in a read each.
    assert world.counted == [("customer_id", "outline", 1)] * 2
    world.held["n"] = Held(False, frozenset({"customer_id"}))
    assert labels() == [f"Plans > {heading}", f"Plans > {filler} {form[:-2]}"]


def test_a_stale_sections_whole_text_keeps_a_word_that_begins_a_hidden_value(
    monkeypatch: pytest.MonkeyPatch, stale_marks: _StaleMarks, waiting_drafts: _WaitingDrafts
) -> None:
    """Fails when a text of a stale section that is served whole (a label shorter than
    `LABEL_CHARS`, an open draft's change note or cleared section) reads `masked` where
    it ends with the first word of a value of a field class the request does not read,
    which the document's outline serves in a heading, also in a label one character
    short of `LABEL_CHARS`; when a label that fills `LABEL_CHARS`, which may end inside
    a value, serves the fragment it ends with; or when a call that lists no such label
    reads its documents' values twice."""

    def mark(n: int, *path: str) -> dict[str, Any]:
        return {
            "source_uri": f"guides/{n}.md",
            "mark_id": f"m-{n}",
            "worst_state": "changed",
            "section_key": "k",
            "section_path": list(path),
            "since": AT,
        }

    # The second address is cut after `ACME`, inside the value. The third is whole, one
    # character short of LABEL_CHARS, and ends with the same word.
    filler = "a" * (knowledge_worklist.LABEL_CHARS - len("Plans >  ACME"))
    short = f"Plans > {filler[1:]} ACME"
    assert len(short) == knowledge_worklist.LABEL_CHARS - 1
    stale_marks.rows = [
        mark(1, "Plans", "ACME"),
        mark(2, "Plans", f"{filler} ACME-7 renewal"),
        mark(3, "Plans", f"{filler[1:]} ACME"),
    ]
    monkeypatch.setattr(knowledge_worklist.document_parses, "section_index", _no_index)
    world = classed_world(
        monkeypatch, [Declaration("n", "customer", "customer_id", "facet:plans/customer")]
    )
    for n in (1, 2, 3):
        world.value(f"guides/{n}.md", "ACME-7", ns="n")
    waiting_drafts.open_drafts = {
        ("n", "guides/1.md"): [
            OpenDraft(
                namespace="n",
                source_uri="guides/1.md",
                draft_id=str(uuid.UUID(int=1)),
                author="process:ci-bot",
                drafted_from="",
                session_id="s-1",
                age_s=7200,
                base_revision=6,
                change_note="Renames the plan for ACME",
                bytes_delta=312,
                clears=(("m-1", "Plans > ACME"),),
            )
        ]
    }
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "writer")

    def served() -> list[tuple[str, list[tuple[str, list[str]]]]]:
        return [
            (e.label, [(d.change_note, d.clears_marks) for d in e.open_drafts or []])
            for e in _run().entries
            if e.kind == "stale_section"
        ]

    first = ("Plans > ACME", [("Renames the plan for ACME", ["Plans > ACME"])])
    assert served() == [first, (f"Plans > {filler} masked", []), (short, [])]
    # The label cut at its end takes a read of its own.
    whole = [("n", "guides/1.md"), ("n", "guides/3.md")]
    assert [items for items, _pairs, _limit in world.reads] == [[("n", "guides/2.md")], whole]
    del stale_marks.rows[1]
    world.reads.clear()
    assert served() == [first, (short, [])]
    assert [items for items, _pairs, _limit in world.reads] == [whole]


def test_a_stale_sections_label_masks_a_value_inside_a_longer_word_of_a_cleaned_heading(
    monkeypatch: pytest.MonkeyPatch, stale_marks: _StaleMarks, waiting_drafts: _WaitingDrafts
) -> None:
    """A heading is cleaned of markup that stands between a value and a letter. Fails when
    the label of a stale section, whole or cut inside the word that holds the value by
    `LABEL_CHARS`, or a section address an open draft clears, holds a value of a field
    class the request does not read inside a longer word and does not read `masked` in
    place of that word; or when the change note listed beside the address is read by
    another rule than the address."""
    path = detect_sections("# Plans\n\n## ACME Corp<sup>TM</sup> renewal\n\nText.\n")[-1].path
    assert path == ("Plans", "ACME CorpTM renewal")
    # The second address is cut inside the value, which a letter stands before.
    filler = "a" * (knowledge_worklist.LABEL_CHARS - len("Plans >  xACME Co"))
    stale_marks.rows = [
        {
            "source_uri": f"guides/{n}.md",
            "mark_id": f"m-{n}",
            "worst_state": "changed",
            "section_key": "k",
            "section_path": ["Plans", title],
            "since": AT,
        }
        for n, title in enumerate((path[1], f"{filler} xACME Corp renewal"), 1)
    ]
    monkeypatch.setattr(knowledge_worklist.document_parses, "section_index", _no_index)
    world = classed_world(
        monkeypatch, [Declaration("n", "customer", "customer_id", "facet:plans/customer")]
    )
    for n in (1, 2):
        world.value(f"guides/{n}.md", "ACME Corp", ns="n")
    waiting_drafts.open_drafts = {
        ("n", "guides/1.md"): [
            OpenDraft(
                namespace="n",
                source_uri="guides/1.md",
                draft_id=str(uuid.UUID(int=1)),
                author="process:ci-bot",
                drafted_from="",
                session_id="s-1",
                age_s=7200,
                base_revision=6,
                change_note="ACME Corporation moved; ACME Corp did not",
                bytes_delta=312,
                clears=(("m-1", "Plans > ACME CorpTM renewal"),),
            )
        ]
    }
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "writer")

    served = [
        (e.label, [(d.change_note, d.clears_marks) for d in e.open_drafts or []])
        for e in _run().entries
        if e.kind == "stale_section"
    ]

    assert served == [
        (
            "Plans > masked renewal",
            [("masked moved; masked did not", ["Plans > masked renewal"])],
        ),
        (f"Plans > {filler} masked", []),
    ]
    # The cut label and the whole texts are masked in a read each.
    assert world.counted == [("customer_id", "outline", 1), ("customer_id", "outline", 3)]


def test_skill_drafts_are_listed_oldest_first_then_by_name(
    monkeypatch: pytest.MonkeyPatch, skill_acts: list[dict[str, Any]]
) -> None:
    skill_acts.extend(
        [
            _act("b-newest", 1, "save", 1, days=5),
            _act("d-same-day", 1, "save", 1, days=2),
            _act("c-same-day", 1, "save", 1, days=2),
            # The draft's own save time decides, not the skill's first save.
            _act("a-oldest-skill", 1, "save", 1, days=0),
            _act("a-oldest-skill", 2, "publish", 1, days=0),
            _act("a-oldest-skill", 3, "save", 2, days=3),
            _act("e-oldest-draft", 1, "save", 1, days=1),
        ]
    )
    _as(monkeypatch, "writer")
    _ch([]).install(monkeypatch)
    order = ["e-oldest-draft", "c-same-day", "d-same-day", "a-oldest-skill", "b-newest"]
    out = _run()
    assert [e.target_key for e in out.entries] == order
    assert [e.waiting_since for e in out.entries] == [
        SAVED + timedelta(days=d) for d in (1, 2, 2, 3, 5)
    ]
    # Under the limit the oldest are the ones listed, and the count stays whole.
    out = _run(limit=2)
    assert [e.target_key for e in out.entries] == order[:2]
    assert (_skill_kind(out).total, _skill_kind(out).truncated) == (5, True)
    # Counted only, no entry is built.
    out = _run(kinds=[])
    assert (_skill_kind(out).total, out.entries) == (5, [])


@pytest.mark.parametrize("role", ["viewer", "writer"])
def test_a_channel_waiting_for_its_notice_is_listed_to_an_admin_alone(
    monkeypatch: pytest.MonkeyPatch, slack_sources: _SlackSources, role: str
) -> None:
    """Fails when a caller below admin, the role that confirms a notice, is told of a
    waiting channel or its count, or when two admins are answered differently."""
    slack_sources.waiting("eng-slack", "C0API", "C0WEB")
    _ch([]).install(monkeypatch)
    _as(monkeypatch, role)
    out = _run(kinds=["channel_pending_notice"])
    assert all(k.kind != "channel_pending_notice" for k in out.kinds) and out.entries == []
    assert {"kind": "channel_pending_notice", "cause": "role", "listing_role": "admin"} in [
        n.model_dump(exclude={"code"}) for n in out.not_listed
    ]
    assert "C0API" not in str(out) and "eng-slack" not in str(out)
    answers = []
    for admin in ("ann", "bo"):
        _as(monkeypatch, "admin", admin)
        out = _run(kinds=["channel_pending_notice"])
        totals = {k.kind: k.total for k in out.kinds}
        assert totals["channel_pending_notice"] == 2 and out.not_listed == []
        answers.append([(e.target_kind, e.target_key, e.ref, e.label) for e in out.entries])
        # A badge's count reads the same total and lists none.
        counted = _run(kinds=["channel_pending_notice"], count_only=True, limit=1)
        assert [(k.kind, k.total) for k in counted.kinds] == [("channel_pending_notice", 2)]
        assert counted.entries == []
    assert (
        answers[0]
        == answers[1]
        == [
            ("channel", "eng-slack", "C0API", "#c0api"),
            ("channel", "eng-slack", "C0WEB", "#c0web"),
        ]
    )


@pytest.mark.parametrize("role", ["viewer", "writer"])
def test_a_channel_a_propose_item_offered_is_listed_to_an_admin_alone(
    monkeypatch: pytest.MonkeyPatch, slack_sources: _SlackSources, role: str
) -> None:
    """Fails when a caller below admin is told of an offered channel or its count, or
    when an offer is listed as a channel waiting for its notice."""
    slack_sources.proposed("eng-slack", "C0API", "C0WEB")
    _ch([]).install(monkeypatch)
    _as(monkeypatch, role)
    out = _run(kinds=["channel_proposed"])
    assert all(k.kind != "channel_proposed" for k in out.kinds) and out.entries == []
    assert "C0API" not in str(out) and "eng-slack" not in str(out)
    _as(monkeypatch, "admin")
    out = _run(kinds=["channel_proposed", "channel_pending_notice"])
    totals = {k.kind: k.total for k in out.kinds}
    assert (totals["channel_proposed"], totals["channel_pending_notice"]) == (2, 0)
    assert [(e.kind, e.target_key, e.ref, e.state, e.label) for e in out.entries] == [
        ("channel_proposed", "eng-slack", "C0API", "proposed", "#c0api"),
        ("channel_proposed", "eng-slack", "C0WEB", "proposed", "#c0web"),
    ]


def test_a_channel_entry_names_the_class_of_its_label_and_is_fenced_over_mcp(
    monkeypatch: pytest.MonkeyPatch, slack_sources: _SlackSources
) -> None:
    """A channel entry's label is the channel's name, or its id while no name was read,
    as the workspace gave them: text the sync stores `imported` on every copy it writes.
    Fails when an entry of either channel kind names no class, or when the fence an MCP
    answer passes through leaves its label as it is or changes the source's name
    (`target_key`) or the channel's id (`ref`), which the confirmation takes."""
    from server.memory.domain.prompt_fence import fence_untrusted

    slack_sources.waiting("eng-slack", "C0API", "C0WEB")
    slack_sources.proposed("ops-slack", "C0OPS")
    slack_sources.details["eng-slack"]["slack_channels"]["C0WEB"]["name"] = ""
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "admin")
    out = _run(kinds=["channel_pending_notice", "channel_proposed"])
    assert sorted((e.kind, e.label, e.source_class) for e in out.entries) == [
        ("channel_pending_notice", "#C0WEB", "imported"),
        ("channel_pending_notice", "#c0api", "imported"),
        ("channel_proposed", "#c0ops", "imported"),
    ]
    served = out.model_dump(mode="json")
    fenced, count = fence_untrusted(served, "0a1b2c3d")
    assert count == 3
    assert fenced["entries"] == [
        e | {"label": f"<<data label 0a1b2c3d>>\n{e['label']}\n<</data 0a1b2c3d>>"}
        for e in served["entries"]
    ]
    # Each address is served exactly as stored.
    assert sorted((e["target_key"], e["ref"]) for e in fenced["entries"]) == [
        ("eng-slack", "C0API"),
        ("eng-slack", "C0WEB"),
        ("ops-slack", "C0OPS"),
    ]


@pytest.mark.parametrize("role", ["viewer", "writer"])
def test_an_extractor_audit_is_listed_to_an_admin_alone(
    monkeypatch: pytest.MonkeyPatch, extractor_audits: _ExtractorAudits, role: str
) -> None:
    """Fails when a caller below admin, the role that labels samples, is told of an
    extractor whose links serve as leads, or when an entry does not name the source,
    extractor and version the audit takes, why it waits and since when."""
    src = KnowledgeSource("o", "n", "tickets", "linear", "11111111-2222-4333-8444-000000000001")
    audited = link_audits.Audited(
        source=src,
        extractor="ticket_refs",
        version=2,
        owner_namespace="n",
        asserter="extractor:tickets/ticket_refs@2",
        serving=serving_of("deployment", 0, 0, floor=0.95, min_labels=50),
        applied_at=AT + timedelta(hours=1),
    )
    extractor_audits.due = [link_audits.Due(audited, "undecided", link_audits.due_label(audited))]
    _ch([]).install(monkeypatch)
    _as(monkeypatch, role)
    out = _run(kinds=["extractor_audit_due"])
    assert all(k.kind != "extractor_audit_due" for k in out.kinds) and out.entries == []
    assert {"kind": "extractor_audit_due", "cause": "role", "listing_role": "admin"} in [
        n.model_dump(exclude={"code"}) for n in out.not_listed
    ]
    assert "tickets" not in str(out)
    _as(monkeypatch, "admin")
    out = _run(kinds=["extractor_audit_due"])
    assert {k.kind: k.total for k in out.kinds}["extractor_audit_due"] == 1
    [e] = out.entries
    assert (e.target_kind, e.target_key, e.ref, e.agent, e.revision, e.state) == (
        "extractor",
        "tickets/ticket_refs@2",
        "tickets/ticket_refs@2",
        "-",
        2,
        "undecided",
    )
    assert e.label == "tickets: ticket_refs v2: undecided; label samples to decide it"
    assert e.waiting_since == AT + timedelta(hours=1)


@pytest.mark.parametrize("role", ["viewer", "writer"])
def test_a_possibly_stale_term_is_listed_to_an_admin_alone(
    monkeypatch: pytest.MonkeyPatch, stale_terms: _StaleTerms, role: str
) -> None:
    """Fails when a caller below admin, the role that confirms a term, is told of a
    possibly stale term or reaches its read, when an entry names the code it points at,
    or when a row of an entry no longer accepted, or of a ref the entry no longer stores,
    is counted."""
    later = AT + timedelta(hours=1)
    stale_terms.flag("customer", "changed", since=later)
    stale_terms.flag("customer", "missing", since=AT + timedelta(hours=2), ref="repo1:src/x.py")
    stale_terms.flag("invoice", "renamed")
    stale_terms.flag("refund", "changed", status="retired")
    stale_terms.flag("order", "missing", stored=False)
    _ch([]).install(monkeypatch)
    _as(monkeypatch, role)
    out = _run(kinds=["stale_term"])
    assert all(k.kind != "stale_term" for k in out.kinds) and out.entries == []
    assert {"kind": "stale_term", "cause": "role", "listing_role": "admin"} in [
        n.model_dump(exclude={"code"}) for n in out.not_listed
    ]
    assert stale_terms.reads == 0
    _as(monkeypatch, "admin")
    out = _run(kinds=["stale_term"])
    (kind,) = [k for k in out.kinds if k.kind == "stale_term"]
    assert (kind.total, kind.truncated, kind.capped) == (2, False, False)
    # The oldest flag first; an entry reads its worst ref's state since its oldest flag,
    # and names the term alone.
    assert [
        (e.target_kind, e.target_key, e.ref, e.agent, e.revision, e.state, e.label)
        for e in out.entries
    ] == [
        ("ontology", "entity_type/invoice", "entity_type/invoice", "-", None, "renamed", "invoice"),
        (
            "ontology",
            "entity_type/customer",
            "entity_type/customer",
            "-",
            None,
            "missing",
            "customer",
        ),
    ]
    assert [e.waiting_since for e in out.entries] == [AT, later]
    assert "src/" not in str(out) and "repo1" not in str(out)


def test_a_stale_term_reads_only_its_refs_in_repositories_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch, stale_terms: _StaleTerms
) -> None:
    """Fails when a stale ref in a repository the caller cannot read gives its entry a
    state or a time, or places it among the entries the caller can settle, or when the
    entry is left out: an entry whose stale refs all lie in such repositories reads
    `stale_hidden` at its term's last write, after the others, as `namespace.list_ontology`
    sets `stale_hidden` alone."""
    hidden = "repo2:src/billing.py#Billing"
    stale_terms.flag("customer", "changed", since=AT + timedelta(hours=3))
    stale_terms.flag("customer", "missing", since=AT, ref=hidden)
    stale_terms.flag("invoice", "renamed", since=AT - timedelta(hours=1), ref=hidden)
    stale_terms.flag("order", "renamed", since=AT + timedelta(hours=2))
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "admin")

    def listed(limit: int = 50) -> tuple[int, list[tuple[str, str, datetime]]]:
        out = _run(kinds=["stale_term"], limit=limit)
        (kind,) = [k for k in out.kinds if k.kind == "stale_term"]
        assert "repo2" not in str(out) and "billing" not in str(out).lower()
        return kind.total, [(e.label, e.state, e.waiting_since) for e in out.entries]

    assert listed() == (
        3,
        [
            ("order", "renamed", AT + timedelta(hours=2)),
            ("customer", "changed", AT + timedelta(hours=3)),
            ("invoice", "stale_hidden", TERM_WRITTEN),
        ],
    )
    assert listed(limit=1) == (3, [("order", "renamed", AT + timedelta(hours=2))])
    # A caller who reads both repositories is told of every ref.
    stale_terms.readable.add("repo2")
    assert listed() == (
        3,
        [
            ("invoice", "renamed", AT - timedelta(hours=1)),
            ("customer", "missing", AT),
            ("order", "renamed", AT + timedelta(hours=2)),
        ],
    )


def test_a_stale_term_reads_hidden_while_the_repository_registry_is_unread(
    monkeypatch: pytest.MonkeyPatch, stale_terms: _StaleTerms
) -> None:
    """Fails when an unread registry serves a ref's state or time, or fails the kind:
    every ref counts as in a repository the caller cannot read, and the answer says it is
    degraded."""
    stale_terms.flag("customer", "changed", since=AT)

    def unread(org: str) -> dict[str, Any]:
        raise RegistryUnread("the registry was not read yet")

    monkeypatch.setattr(namespace_ontology, "repositories_by_id", unread)
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "admin")
    with degradations.scoped():
        out = _run(kinds=["stale_term"])
        noted = degradations.current()
    assert [(e.label, e.state, e.waiting_since) for e in out.entries] == [
        ("customer", "stale_hidden", TERM_WRITTEN)
    ]
    assert "repo_registry_unread" in str(noted)


def test_a_viewer_never_reaches_the_skill_lister(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the skill read runs for a caller below writer, or when a viewer learns
    a draft or a count."""
    reads: list[str] = []

    async def namespace_acts(org: str, namespaces: list[str]) -> list[dict[str, Any]]:
        reads.append(org)
        return [_act("deploy-notes", 1, "save", 1)]

    monkeypatch.setattr(skills_store, "namespace_acts", namespace_acts)
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "viewer")
    for asked in (None, ["skill_draft"], ["skill_evidence_changed"], []):
        out = _run(kinds=asked)
        assert all(k.kind not in ("skill_draft", "skill_evidence_changed") for k in out.kinds)
        assert [n.model_dump() for n in out.not_listed] == [
            {"kind": "entity_suggestion", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "stale_term", "cause": "role", "listing_role": "admin", "code": ""},
            {
                "kind": "skill_evidence_changed",
                "cause": "role",
                "listing_role": "writer",
                "code": "",
            },
            {"kind": "report", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "answer_report", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "decision_orphaned", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "duplicate", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "curator_draft", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "live_operation", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "skill_draft", "cause": "role", "listing_role": "writer", "code": ""},
            {"kind": "document_draft", "cause": "role", "listing_role": "writer", "code": ""},
            {"kind": "suite_draft", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "extractor_audit_due", "cause": "role", "listing_role": "admin", "code": ""},
            {
                "kind": "channel_pending_notice",
                "cause": "role",
                "listing_role": "admin",
                "code": "",
            },
            {"kind": "channel_proposed", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "observed_waiting", "cause": "role", "listing_role": "admin", "code": ""},
            {
                "kind": "accountable_person_needed",
                "cause": "role",
                "listing_role": "admin",
                "code": "",
            },
            {"kind": "acknowledgement_due", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "declaration_due", "cause": "role", "listing_role": "admin", "code": ""},
            {"kind": "correction", "cause": "role", "listing_role": "writer", "code": ""},
            {
                "kind": "kept_person_inactive",
                "cause": "role",
                "listing_role": "admin",
                "code": "",
            },
        ]
        assert out.entries == []
    assert reads == []
    # A writer is listed the skill drafts and not the entity suggestions, the possibly
    # stale terms, the reports, the orphaned decisions, the duplicates, the curator's
    # drafted answers or the suites whose draft cases wait, or the people who left with kept
    # memories, which an admin lists.
    withheld_below_admin = [
        "entity_suggestion",
        "stale_term",
        "report",
        "answer_report",
        "decision_orphaned",
        "duplicate",
        "curator_draft",
        "live_operation",
        "suite_draft",
        "extractor_audit_due",
        "channel_pending_notice",
        "channel_proposed",
        "observed_waiting",
        "accountable_person_needed",
        "acknowledgement_due",
        "declaration_due",
        "kept_person_inactive",
    ]
    for role, withheld in (("writer", withheld_below_admin), ("admin", [])):
        _as(monkeypatch, role)
        out = _run()
        assert [e.target_key for e in out.entries] == ["deploy-notes"]
        assert [n.kind for n in out.not_listed] == withheld
    # Each of writer and admin runs both writer skill listers (`skill_draft` and
    # `skill_evidence_changed`).
    assert len(reads) == 4


def test_the_kinds_are_answered_in_the_fixed_order(monkeypatch: pytest.MonkeyPatch) -> None:
    # An admin lists every kind of the table.
    _as(monkeypatch, "admin")
    table = [k.kind for k in KINDS]
    assert set(table) <= set(FIXED_ORDER)
    assert table == [name for name in FIXED_ORDER if name in table]
    _ch([]).install(monkeypatch)
    assert [k.kind for k in _run().kinds] == table


def test_every_kind_names_a_registered_settling_op_a_listing_role_and_a_rule_version() -> None:
    above_op: list[str] = []
    for k in KINDS:
        # The op a kind names is a registered one, and the role it names is the op's own,
        # or above it where the op's handler asks more of a caller.
        declared = OPERATIONS_BY_NAME[k.settle_op].required_role.name.lower()
        assert grant_rank(k.settle_role) >= grant_rank(declared), k.kind
        if k.settle_role != declared:
            above_op.append(k.kind)
        assert k.listing_role in LISTING_ROLES == ("viewer", "writer", "admin")
        assert k.rule_version >= 1
    # decision.review admits a participant with read access for a meeting it was in, and a
    # writer for any decision, the decisions of an owner who left included.
    # memory.proposal_decide admits a writer for the session
    # memories it wrote in its own namespace; an accept takes an admin who did not propose
    # the row. knowledge.source.update changes a source only for an admin of its namespace.
    # memory.delete_unreadable deletes a memory kept for another person only for an admin.
    assert above_op == [
        "discussion_decision",
        "decision_owner_inactive",
        "decision_owner_unadmitted",
        "proposal",
        "channel_pending_notice",
        "channel_proposed",
        "observed_waiting",
        "accountable_person_needed",
        "acknowledgement_due",
        "declaration_due",
        "kept_person_inactive",
    ]
    # The kinds of memory rows are listed to every reader of the namespace, but the
    # duplicates, which only an admin lists, as memory.dedup_list. The proposals leave out
    # another writer's captures outside the caller's own namespace since rule 2.
    assert [(k.kind, k.listing_role, k.rule_version) for k in ROW_KINDS] == [
        ("conflict", "viewer", 1),
        ("evidence_changed", "viewer", 1),
        ("stale_verification", "viewer", 1),
        ("proposal", "viewer", 2),
        ("duplicate", "admin", 1),
    ]
    duplicate = next(k for k in KINDS if k.kind == "duplicate")
    assert (duplicate.settle_op, duplicate.settle_role) == ("memory.dedup_resolve", "admin")
    # A writer saves the text of a fact whose evidence changed.
    changed = next(k for k in KINDS if k.kind == EVIDENCE_CHANGED)
    assert (changed.settle_op, changed.settle_role) == ("memory.update_by_id", "writer")
    # A kind that is not a memory row has its lister.
    listed = {
        k.kind: (k.listing_role, k.settle_op, k.settle_role, k.rule_version)
        for k in KINDS
        if not k.row
    }
    assert set(listed) == set(worklist_app.LISTERS)
    assert listed == {
        # A correction is its writers' to list, each their own, and an admin's to accept.
        "correction": ("writer", "knowledge.corrections.apply", "admin", 1),
        # A drafted answer is its admins' to read and to decide.
        "curator_draft": ("admin", "learnings.review", "admin", 1),
        # A proposed live operation is its admins' to read and to approve into the spec.
        "live_operation": ("admin", "learnings.review", "admin", 1),
        # A writer revises a disputed definition; an admin's record that both apply is in
        # the reason's words.
        "definition_dispute": ("viewer", "memory.update_by_id", "writer", 1),
        # A meeting or chat decision is every reader's to see, a writer's to review and a
        # participant's to confirm.
        "discussion_decision": ("viewer", "decision.review", "writer", 1),
        # The open decisions of an owner who left are a writer's to see and to review, and
        # a private one's also a participant's of its item, with read access.
        "decision_owner_inactive": ("viewer", "decision.review", "writer", 1),
        "decision_orphaned": ("admin", "decision.purge_orphaned", "admin", 1),
        # A private decision whose owner lost access is its reviewers' to see and reassign.
        "decision_owner_unadmitted": ("viewer", "decision.review", "writer", 1),
        # A seeder's candidate is every reader's to see, as learnings.list shows it, and
        # its admins' to decide.
        "learning": ("viewer", "learnings.review", "admin", 1),
        # An agent's document draft is its writers' to list, and a person's with writer
        # role to publish or reject.
        "document_draft": ("writer", "knowledge.draft_decide", "writer", 1),
        # A writer revises a memory the users contradicted; an admin dismisses the
        # corrections when it still holds, in the reason's words.
        "user_contradicted": ("viewer", "memory.update_by_id", "writer", 1),
        # A memory agents reported as misleading is every reader's to see and a writer's to
        # correct, expire or verify.
        "misleading_memory": ("viewer", "memory.update_by_id", "writer", 1),
        # The report queue is its admins' to list and to settle.
        "report": ("admin", "knowledge.reports.update", "admin", 1),
        # An answer report is its namespace's admins' to list and to close.
        "answer_report": ("admin", "assistant.feedback.close", "admin", 1),
        "review": ("viewer", "stewardship.review", "writer", 1),
        # A draft is its writers' to read and an admin's to decide.
        "skill_draft": ("writer", "skill.decide", "admin", 1),
        # A published skill whose cited evidence changed is its writers' to list and revise.
        "skill_evidence_changed": ("writer", "skill.save", "writer", 1),
        # A suite and its draft cases are its admins' to read, and a draft leaves the
        # wait when an admin publishes a case under its id.
        "suite_draft": ("admin", "knowledge.suites.publish", "admin", 1),
        # An extractor version whose links serve as leads is its admins' to list and to
        # audit.
        "extractor_audit_due": ("admin", "knowledge.links.audit", "admin", 1),
        # A channel waiting for its notice is its admins' to list and to confirm.
        "channel_pending_notice": ("admin", "knowledge.source.update", "admin", 1),
        # A channel a propose item offered is its admins' to list and to confirm.
        "channel_proposed": ("admin", "knowledge.source.update", "admin", 1),
        # An observed source's waiting presenters are its admins' to list, and a
        # cadence an admin sets admits them.
        "observed_waiting": ("admin", "knowledge.source.update", "admin", 1),
        # A binding whose accountable person left is its admins' to list and to rebind.
        "accountable_person_needed": ("admin", "knowledge.source.update", "admin", 1),
        # A source due an acknowledgement or a declaration is its admins' to list, and a
        # person admin's acknowledgement or declaration settles it.
        "acknowledgement_due": ("admin", "knowledge.source.update", "admin", 1),
        "declaration_due": ("admin", "knowledge.source.update", "admin", 1),
        # A stale section is every reader's to see and a writer's to fix or confirm.
        "stale_section": ("viewer", "knowledge.update_metadata", "writer", 1),
        # A possibly stale vocabulary term is its admins' to read and to confirm, as only
        # an admin edits the vocabulary.
        "stale_term": ("admin", "namespace.confirm_ontology", "admin", 1),
        # A memory resting on a changed upstream is every reader's to see and a writer's
        # to settle by writing its link again.
        "upstream_changed": ("viewer", "memory.link", "writer", 1),
        # A memory that names something of a replaced decision is every reader's to see and
        # a writer's to confirm once a person says it holds.
        "names_replaced": ("viewer", "memory.verify", "writer", 1),
        "publication_declined": ("viewer", "memory.publish_request", "viewer", 1),
        "publication_requested": ("viewer", "memory.publish_decline", "viewer", 1),
        # A memory that reads for nobody as an item of its label left is every reader's
        # to list, each shown the rows it may delete, and deleted by id.
        "label_item_gone": ("viewer", "memory.delete_unreadable", "viewer", 1),
        # The memories kept for a person who left are the namespace's admins' to list and
        # to delete.
        "kept_person_inactive": ("admin", "memory.delete_unreadable", "admin", 1),
        # An entity kind's suggestions are its admins' to list and to decide.
        "entity_suggestion": ("admin", "entity.decide", "admin", 1),
        # A suggestion is every reader's to see and a writer's to accept or reject.
        LINK_SUGGESTION: ("viewer", "memory.suggestion_decide", "writer", 1),
        # What an agent asked to change is every reader's to see and a writer's to decide.
        "change_request": ("viewer", "memory.change_request_decide", "writer", 1),
        # A question is every reader's to see, for them or for anyone, and a writer's to
        # answer.
        "question": ("viewer", "question.answer", "writer", 1),
        # A labelled output is every reader's to list, counted only to a holder of the
        # label's declassify role or the target's admin, and a person's to declassify.
        "labelled_output": ("viewer", "governance.declassify", "viewer", 1),
    }
    assert worklist_app.LISTERS["upstream_changed"] is upstream_worklist.list_upstream_changed
    assert worklist_app.LISTERS["stale_section"] is knowledge_worklist.stale_sections
    # The stale terms' read serves each entry's state and time from the refs into
    # repositories the caller reads.
    assert worklist_app.LISTERS["stale_term"] is ontology_worklist.stale_terms
    assert "stale_term" not in worklist_app.ANY_CALLER
    assert worklist_app.LISTERS["skill_draft"] is skill_worklist.waiting_drafts
    assert worklist_app.LISTERS["suite_draft"] is knowledge_worklist.suite_drafts_waiting
    # The suite read names no caller: one read answers every admin's call.
    assert "suite_draft" in worklist_app.ANY_CALLER
    # Nor does the waiting channels' read.
    assert worklist_app.LISTERS["channel_pending_notice"] is knowledge_worklist.channels_waiting
    assert "channel_pending_notice" in worklist_app.ANY_CALLER
    assert worklist_app.LISTERS["channel_proposed"] is knowledge_worklist.channels_proposed
    assert "channel_proposed" in worklist_app.ANY_CALLER
    assert worklist_app.LISTERS["observed_waiting"] is knowledge_worklist.observed_waiting
    assert "observed_waiting" in worklist_app.ANY_CALLER
    assert (
        worklist_app.LISTERS["accountable_person_needed"]
        is knowledge_worklist.accountable_people_needed
    )
    assert "accountable_person_needed" in worklist_app.ANY_CALLER
    assert worklist_app.LISTERS["acknowledgement_due"] is knowledge_worklist.acknowledgements_due
    assert worklist_app.LISTERS["declaration_due"] is knowledge_worklist.declarations_due
    assert {"acknowledgement_due", "declaration_due"} <= worklist_app.ANY_CALLER
    # Nor the entity suggestions' read.
    assert (
        worklist_app.LISTERS["entity_suggestion"]
        is entity_suggestions_app.entity_suggestions_waiting
    )
    assert "entity_suggestion" in worklist_app.ANY_CALLER
    assert worklist_app.LISTERS["report"] is knowledge_worklist.open_reports
    # The answer reports' read names no caller: every admin of the namespace reads the same.
    assert worklist_app.LISTERS["answer_report"] is feedback_app.answer_reports_waiting
    assert "answer_report" in worklist_app.ANY_CALLER
    assert worklist_app.LISTERS["curator_draft"] is worklist_app._curator_drafts
    assert worklist_app.LISTERS["live_operation"] is worklist_app._operation_drafts
    assert worklist_app.LISTERS["correction"] is knowledge_worklist.corrections_waiting
    assert worklist_app.LISTERS["document_draft"] is knowledge_worklist.document_drafts_waiting
    assert "correction" not in worklist_app.ANY_CALLER
    # The labelled outputs come after the corrections, and their lister reads its caller.
    assert KINDS[-6].kind == "labelled_output"
    # Then the publication requests naming the caller and the caller's declined ones.
    assert [k.kind for k in KINDS[-5:-3]] == ["publication_requested", "publication_declined"]
    assert worklist_app.LISTERS["publication_requested"] is publish_requests.requested_waiting
    assert worklist_app.LISTERS["publication_declined"] is publish_requests.declined_waiting
    # Then the memories that read for nobody: those whose items left, and those kept for
    # people who left.
    assert [k.kind for k in KINDS[-3:-1]] == ["label_item_gone", "kept_person_inactive"]
    assert worklist_app.LISTERS["label_item_gone"] is items_gone.gone_waiting
    assert worklist_app.LISTERS["kept_person_inactive"] is items_gone.kept_inactive_waiting
    assert worklist_app.LISTERS["labelled_output"] is labelled_list.labelled_outputs_waiting
    assert "labelled_output" not in worklist_app.ANY_CALLER
    # The kind is the table's last, so its read takes the time the others left.
    assert KINDS[-1].kind == "names_replaced"
    assert worklist_app.LISTERS["names_replaced"] is names_replaced_worklist.list_names_replaced
    # A lister that reads its caller counts a caller below admin less than an admin, so
    # the stored count of its kind is shown to an admin alone. The upstream kind reads
    # its caller for an entry's count of other writers' rows alone: its total is the
    # namespace's whoever reads. The suggestion kind reads its caller for the held rows it
    # sees, as the proposals do, whatever its role, the misleading kind for its read scope,
    # the kinds of the change requests and of the replaced decisions for its label scope,
    # the publication kinds list the requests naming the caller, or the caller's own,
    # whatever its role, the kind of people who left with kept memories answers a bot's
    # token nothing, the decision kinds count the private decisions whose item's list
    # admits the caller, and the changed skill evidence is judged under the caller's
    # label scope of each cited namespace. The stale terms' kind reads the caller's
    # repositories for each entry's state and time alone: its total is the namespace's
    # whoever reads. The kind of owners who left counts none of the namespace's own
    # decisions below writer, so its stored count is shown from writer up.
    by_reach = {
        "upstream_changed",
        "stale_term",
        LINK_SUGGESTION,
        "change_request",
        "misleading_memory",
        "names_replaced",
        "discussion_decision",
        "decision_owner_inactive",
        "decision_owner_unadmitted",
        "publication_requested",
        "publication_declined",
        "kept_person_inactive",
        "skill_evidence_changed",
    }
    assert by_reach.isdisjoint(worklist_app.ANY_CALLER)
    assert worklist_app.LISTERS["misleading_memory"] is clean_up.misleading_memories
    assert worklist_app.LISTERS[LINK_SUGGESTION] is link_suggestions.waiting_for_worklist
    assert worklist_rules.NARROWED_BELOW_ADMIN == (
        set(worklist_app.LISTERS) - worklist_app.ANY_CALLER - by_reach
    )
    assert worklist_rules.NARROWED_BELOW_WRITER == {"decision_owner_inactive"}


def test_a_reason_names_the_owning_agent_exactly_while_the_owner_rule_lists_its_settling_op() -> (
    None
):
    for k in KINDS:
        assert (OWNER_SETTLES in k.reason) == (k.settle_op in agents.OWNER_OPS), k.kind
    # The rule lists one kind's op and not another's, so the check above compares both directions.
    assert any(k.settle_op in agents.OWNER_OPS for k in KINDS)
    assert any(k.settle_op not in agents.OWNER_OPS for k in KINDS)


def test_the_conflict_kind_keeps_the_role_its_operation_declares() -> None:
    conflict = next(k for k in KINDS if k.kind == "conflict")
    declared = OPERATIONS_BY_NAME["conflicts.resolve"].required_role.name.lower()
    assert (conflict.settle_op, conflict.settle_role) == ("conflicts.resolve", declared)
    assert conflict.reason == (
        "The row contradicts another live row of the namespace; both stay marked as "
        "conflicted until the pair is settled. An admin of the namespace settles it; in an "
        "agent's own namespace that agent settles it too."
    )


def test_the_proposal_kind_names_the_role_that_accepts_it() -> None:
    # A writer's accept of a proposal is refused (`proposals._gate`): the kind names the
    # admin, and the writer only where it decides its own session memories.
    proposal = next(k for k in KINDS if k.kind == "proposal")
    assert (proposal.settle_op, proposal.settle_role) == ("memory.proposal_decide", "admin")
    assert proposal.reason.startswith(
        "The row was written as a proposal and waits for a person to accept or reject it. "
        "A signed-in admin of the namespace who did not propose it accepts it, and an "
        "admin rejects it; in a namespace that is its writer's own, the writer keeps or "
        "drops a session memory it wrote."
    )


def test_a_kind_above_the_callers_role_is_named_in_not_listed_with_no_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listers = _table(
        monkeypatch,
        _kind("review", "admin"),
        _kind("report", "writer"),
        review=_Lister("review"),
        report=_Lister("report"),
    )
    _ch([_row("conflict", 1)]).install(monkeypatch)
    _as(monkeypatch, "writer")
    # Named or not, the kind is withheld.
    for asked in (None, ["review"], []):
        out = _run(kinds=asked)
        assert [k.kind for k in out.kinds] == [*READER_ROWS, "report"]
        assert [n.model_dump() for n in out.not_listed] == [
            {"kind": "review", "cause": "role", "listing_role": "admin", "code": ""}
        ]
        assert all(e.kind != "review" for e in out.entries)
        assert "review" not in out.unknown_kinds
    assert listers["review"].limits == []
    # The kind at the caller's own role is read, and the lister is told who asks.
    assert listers["report"].limits == [10, 0, 0]
    assert listers["report"].callers[0] == Caller("writer", "ann")

    _as(monkeypatch, "admin")
    out = _run()
    assert out.not_listed == []
    review = next(k for k in out.kinds if k.kind == "review")
    assert (review.total, review.listing_role, review.capped) == (3, "admin", True)
    assert [e.kind for e in out.entries] == ["review"] * 3 + ["report"] * 3

    _as(monkeypatch, "viewer")
    assert [n.kind for n in _run().not_listed] == ["review", "report"]


def test_a_lister_that_raises_makes_its_kind_unavailable_and_the_rest_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _table(
        monkeypatch,
        _kind("report"),
        _kind("review"),
        _kind("correction"),
        report=_Lister("report", error=BackendUnavailableError("the store is away")),
        review=_Lister("review", total=2),
        correction=_Lister("correction", error=RuntimeError("secret text of a row")),
    )
    _ch([_row("conflict", 1, total=4)]).install(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=worklist_app.log.name), degradations.scoped():
        out = _run()
        noted = degradations.current()
    # The response says it is smaller than the whole, by kind and with no error text.
    assert noted == [
        "namespace.worklist: kind_unavailable (report)",
        "namespace.worklist: kind_unavailable (correction)",
    ]
    assert [(k.kind, k.total) for k in out.kinds] == [
        ("conflict", 4),
        ("evidence_changed", 0),
        ("stale_verification", 0),
        ("proposal", 0),
        ("review", 2),
    ]
    assert [(n.kind, n.cause, n.code) for n in out.not_listed] == [
        ("report", "unavailable", "BACKEND_UNAVAILABLE"),
        ("correction", "unavailable", "INTERNAL_ERROR"),
    ]
    assert [i.kind for i in out.items] == ["conflict"]
    assert [e.kind for e in out.entries] == ["review", "review"]
    # One line a failed kind, with the kind and the error's class and not its text.
    logged = [r.getMessage() for r in caplog.records]
    assert logged == [
        "worklist kind report could not be read: BackendUnavailableError",
        "worklist kind correction could not be read: RuntimeError",
    ]


def test_a_call_reads_one_statement_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The memory-row statements, then each lister once the one before it answered or
    failed: a call holds one statement at a time, however many kinds the table has. A
    statement waits before it answers, as a real one does, so a lister started beside
    the row statements is reading when one answers."""
    order: list[str] = []
    running: list[str] = []
    most = [0]

    class _Waits(RecordingCH):
        async def query_all(self, *args: Any, **kw: Any) -> list[dict[str, Any]]:
            await asyncio.sleep(0)
            return await super().query_all(*args, **kw)

        async def query_one(self, *args: Any, **kw: Any) -> dict[str, Any] | None:
            await asyncio.sleep(0)
            return await super().query_one(*args, **kw)

    class _Slow(_Lister):
        async def __call__(
            self, org: str, namespace: str, limit: int, caller: Caller
        ) -> tuple[int, bool, list[Entry]]:
            order.append(self.kind)
            running.append(self.kind)
            most[0] = max(most[0], len(running))
            try:
                # A statement's wait: every other task that is ready runs meanwhile.
                for _ in range(3):
                    await asyncio.sleep(0)
                return await super().__call__(org, namespace, limit, caller)
            finally:
                running.remove(self.kind)

    def statement(name: str, rows: list[dict[str, Any]]) -> Any:
        def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            # No lister reads while a memory-row statement does.
            assert not running
            order.append(name)
            return rows

        return answer

    listers = _table(
        monkeypatch,
        _kind("report"),
        _kind("review"),
        _kind("correction"),
        report=_Slow("report"),
        review=_Slow("review", error=BackendUnavailableError("the store is away")),
        correction=_Slow("correction"),
    )
    ch = _Waits().on(RANKING, statement("ranking", [_row("conflict", 1)]))
    ch.on(USAGE, statement("usage", [])).on(SERVED_SUM, statement("served", [{"served": 0}]))
    ch.on(RUNS, statement("runs", [])).install(monkeypatch)
    out = _run()
    assert order == ["ranking", "usage", "served", "runs", "report", "review", "correction"]
    assert most == [1]
    # Each lister ran once, and the one after a failed lister still answered.
    assert [len(lister.limits) for lister in listers.values()] == [1, 1, 1]
    assert [e.kind for e in out.entries] == ["report"] * 3 + ["correction"] * 3
    assert [n.kind for n in out.not_listed] == ["review"]


class _Numbered(_Lister):
    """A lister whose answer names its read: the total is the read's number. The first
    read waits for `gate`; `most` is the most reads that ran at once and `stopped` the
    reads that were cancelled."""

    def __init__(self, kind: str, fails: tuple[int, ...] = ()) -> None:
        super().__init__(kind)
        self.fails = fails
        self.stopped: list[int] = []
        self.reads = self.running = self.most = 0
        self.reading, self.gate = asyncio.Event(), asyncio.Event()

    async def __call__(
        self, org: str, namespace: str, limit: int, caller: Caller
    ) -> tuple[int, bool, list[Entry]]:
        self.reads += 1
        number = self.reads
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            await super().__call__(org, namespace, limit, caller)
            if number == 1:
                self.reading.set()
                await self.gate.wait()
            # A statement's wait.
            await asyncio.sleep(0)
            if number in self.fails:
                raise OverloadedError("the pool is full")
            return number, False, []
        except asyncio.CancelledError:
            self.stopped.append(number)
            raise
        finally:
            self.running -= 1


async def _call(**kw: Any) -> NamespaceWorklistOutput:
    inp = NamespaceWorklistInput(**{"org": "o", "namespace": "n", **kw})
    return await namespace_worklist.handle_namespace_worklist(inp)


async def _asked() -> None:
    """Every task that is ready runs until it waits: a call started before reaches its
    lister, which answers no statement without waiting."""
    for _ in range(10):
        await asyncio.sleep(0)


def _read_number(out: NamespaceWorklistOutput, kind: str = "report") -> int:
    """The number of the read that answered `kind` in `out`."""
    (total,) = [k.total for k in out.kinds if k.kind == kind]
    return total


def test_calls_that_ask_while_a_lister_reads_share_the_read_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when each of forty calls runs its own read of a lister, when two reads of
    one lister run at once, or when a call is answered by a read that had started
    before the call asked: that read may not hold what the caller wrote."""
    _ch([]).install(monkeypatch)

    async def scenario() -> tuple[NamespaceWorklistOutput, list[NamespaceWorklistOutput]]:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Numbered("report")).values()
        first = asyncio.create_task(_call())
        await lister.reading.wait()
        later = [asyncio.create_task(_call()) for _ in range(39)]
        await _asked()
        lister.gate.set()
        answers = await first, await asyncio.gather(*later)
        assert (lister.reads, lister.most) == (2, 1)
        return answers

    first, later = asyncio.run(scenario())
    assert _read_number(first) == 1
    assert [_read_number(out) for out in later] == [2] * 39
    # Nothing is kept once the calls are answered: the next call reads again.
    assert (worklist_app._next, worklist_app._running) == ({}, {})


def test_calls_that_differ_share_no_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a call is answered by the read of another limit, another caller,
    another namespace, another org or another read scope: the last three would serve
    one reader what another may read."""
    _ch([]).install(monkeypatch)
    subjects = iter(["ann", "ann", "bob", "ann", "ann", "ann", "ann"])
    own = ReadFilters("own_user", "ann", None)

    async def caller(org: str, namespace: str) -> Caller:
        return Caller("viewer", next(subjects))

    monkeypatch.setattr(namespace_worklist, "caller_on", caller)
    monkeypatch.setattr(_Numbered, "reach", (("o", "n"), ("o", "m"), ("p", "n")))
    # The stand-in kind answers each caller its own: no read of it is shared by two.
    monkeypatch.setattr(worklist_app, "ANY_CALLER", frozenset())

    async def scenario() -> _Numbered:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Numbered("report")).values()
        first = asyncio.create_task(_call(limit=5))
        await lister.reading.wait()
        # Another limit, another caller, a call that names no kind and so counts only,
        # another namespace and another org.
        later = [
            asyncio.create_task(_call(**kw))
            for kw in (
                {"limit": 6},
                {"limit": 5},
                {"limit": 5, "kinds": []},
                {"limit": 5, "namespace": "m"},
                {"limit": 5, "org": "p"},
            )
        ]
        # The first call's arguments under another read scope.
        with read_filters_bound(None, own):
            later.append(asyncio.create_task(_call(limit=5)))
        await _asked()
        # Each read its own and answered, with none waiting for the first to end.
        assert (lister.reads, lister.running) == (7, 1)
        lister.gate.set()
        await asyncio.gather(first, *later)
        return lister

    lister = asyncio.run(scenario())
    assert lister.limits == [5, 6, 5, 0, 5, 5, 5]
    assert [c.subject for c in lister.callers] == ["ann", "ann", "bob", "ann", "ann", "ann", "ann"]
    # Each read with the arguments and the scope of its own call.
    assert lister.asked == [("o", "n")] * 4 + [("o", "m"), ("p", "n"), ("o", "n")]
    assert lister.scopes == [WHOLE_NAMESPACE] * 6 + [own]


def test_calls_of_one_subject_under_two_principals_share_no_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a person's call is answered by the read of an agent's call that names
    the same subject: a lister that reads its caller would serve one principal what the
    other opened."""
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "writer")
    principals = iter(["human:ann", "process:ann", "human:ann"])
    monkeypatch.setattr(worklist_app, "acting_actor", lambda: next(principals))
    monkeypatch.setattr(worklist_app, "ANY_CALLER", frozenset())

    async def scenario() -> _Numbered:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Numbered("report")).values()
        first = asyncio.create_task(_call())
        await lister.reading.wait()
        agent = asyncio.create_task(_call())
        await _asked()
        # The agent's call reads at once; the person's second call waits for a read of
        # its own principal.
        again = asyncio.create_task(_call())
        await _asked()
        assert (lister.reads, lister.running) == (2, 1)
        lister.gate.set()
        answers = await asyncio.gather(first, agent, again)
        assert [_read_number(out) for out in answers] == [1, 2, 3]
        return lister

    assert asyncio.run(scenario()).reads == 3


@pytest.mark.parametrize("moved", ["item_view", "audience"])
def test_calls_of_one_principal_under_two_per_item_views_share_no_read(
    monkeypatch: pytest.MonkeyPatch, moved: str
) -> None:
    """Fails when a call is answered by the read of the same principal's call made under
    another per-item scope or audience, one label scope of the namespace for both: a
    lister that checks items' lists, such as `discussion_decision` with a collection's
    per-item decisions, would serve a call sent without `include_per_item` the items the
    other call's scope serves, and a call for a group the items its caller alone reads."""
    from contextlib import nullcontext

    from server.auth import reach
    from server.core import label_scope

    _ch([]).install(monkeypatch)
    _as(monkeypatch, "writer")
    moves = [False, True, False]
    views, narrowed = iter(moves), iter(moves if moved == "audience" else [False] * 3)
    if moved == "item_view":
        monkeypatch.setattr(
            worklist_app, "namespace_labels", SimpleNamespace(item_view=lambda: next(views))
        )

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(worklist_app, "ANY_CALLER", frozenset())
    group = reach.Reach(org="o", audience=reach.Audience("group", "x", "group:x"))

    def started() -> asyncio.Task[NamespaceWorklistOutput]:
        with reach.bound(group) if next(narrowed) else nullcontext():
            return asyncio.create_task(_call())

    async def scenario() -> _Numbered:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Numbered("report")).values()
        first = started()
        await lister.reading.wait()
        other = started()
        await _asked()
        # The other view's call reads at once; the first view's second call waits for the
        # read after the first.
        again = started()
        await _asked()
        assert (lister.reads, lister.running) == (2, 1)
        lister.gate.set()
        answers = await asyncio.gather(first, other, again)
        assert [_read_number(out) for out in answers] == [1, 2, 3]
        return lister

    assert asyncio.run(scenario()).reads == 3


def test_every_caller_shares_the_read_of_a_kind_that_answers_them_all_the_same(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when forty callers of one namespace each run their own read of a kind
    whose lister answers them all the same."""
    _ch([]).install(monkeypatch)
    subjects = (f"member-{n}" for n in range(40))

    async def caller(org: str, namespace: str) -> Caller:
        return Caller("viewer", next(subjects))

    monkeypatch.setattr(namespace_worklist, "caller_on", caller)
    monkeypatch.setattr(worklist_app, "ANY_CALLER", frozenset({"report"}))

    async def scenario() -> list[NamespaceWorklistOutput]:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Numbered("report")).values()
        first = asyncio.create_task(_call())
        await lister.reading.wait()
        later = [asyncio.create_task(_call()) for _ in range(39)]
        await _asked()
        lister.gate.set()
        answers = await asyncio.gather(first, *later)
        assert (lister.reads, lister.most) == (2, 1)
        return answers

    first, *later = asyncio.run(scenario())
    assert [_read_number(out) for out in (first, *later)] == [1] + [2] * 39


@pytest.mark.parametrize("any_caller", [True, False], ids=["any-caller", "per-caller"])
def test_calls_under_two_label_scopes_share_no_read(
    monkeypatch: pytest.MonkeyPatch, any_caller: bool
) -> None:
    """Fails when a call is answered by a read made under another label scope: one caller's
    call for `group:x`, whose scope leaves out rows the caller alone reads, would be served
    the rows read for the caller alone, whether the kind's read is shared by every caller
    or by the calls of one."""
    from server.auth import reach
    from server.core import label_scope

    _ch([]).install(monkeypatch)
    entry = "finance#0:default_label"

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        bound = reach.current()
        hides = bound is not None and bound.audience.kind == "group"
        return LabelScope(
            targets=targets, unheld={t: (entry,) for t in targets or ()} if hides else {}
        )

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(worklist_app, "ANY_CALLER", frozenset({"report"} if any_caller else ()))
    alone = reach.Reach(org="o")
    group = reach.Reach(org="o", audience=reach.Audience("group", "x", "group:x"))

    async def scenario() -> list[NamespaceWorklistOutput]:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Numbered("report")).values()
        with reach.bound(alone):
            first = asyncio.create_task(_call())
        await lister.reading.wait()
        with reach.bound(group):
            shared = asyncio.create_task(_call())
        with reach.bound(alone):
            again = asyncio.create_task(_call())
        await _asked()
        # The group's call reads at once; the second call for the caller alone waits for
        # the read after the first.
        assert (lister.reads, lister.running) == (2, 1)
        lister.gate.set()
        return await asyncio.gather(first, shared, again)

    assert [_read_number(out) for out in asyncio.run(scenario())] == [1, 2, 3]


# The caller each call of the skill evidence case is made by, set before its task starts.
_CITING_CALLER: contextvars.ContextVar[str] = contextvars.ContextVar("citing_caller")
# A memory a published skill of `n` cites in `x`, stored in `x`'s derived shadow under
# label set 7: available to a caller whose labels read the set.
_CITED = {
    "org": "o",
    "namespace": "x~derived",
    "memory_id": "00000000-0000-0000-0000-0000000000c1",
    "memory_key": "cited",
    "label_set_id": 7,
    "input_namespaces": ["r#0:default_label"],
    "reach_removed": [],
}


class _CitedRead(_Numbered):
    """The skill evidence kind's read of the one skill that cites `_CITED`: the skill is
    listed unless the caller's label scope of `x` reads the memory, and a read that reads
    it notes it for its request's audit rows."""

    async def __call__(
        self, org: str, namespace: str, limit: int, caller: Caller
    ) -> tuple[int, bool, list[Entry]]:
        from server.core import audit_label, label_scope

        await super().__call__(org, namespace, limit, caller)
        if label_scope.admits(_CITED, await label_scope.scope(org, ["x"])):
            audit_label.note(_CITED)
            return 0, False, []
        return 1, False, []


@pytest.mark.parametrize("holder_first", [True, False], ids=["holder-first", "other-first"])
def test_two_callers_of_the_skill_evidence_kind_share_no_read(
    monkeypatch: pytest.MonkeyPatch, holder_first: bool
) -> None:
    """Fails when `skill_evidence_changed` is in `ANY_CALLER`. Its lister judges each cited
    memory under the caller's label scope of the namespace it is cited in, which the scope
    of the worklist's namespace does not hold, so two callers with one scope of `n` would
    share a read: one whose labels do not read the cited memory would be told whether it
    lives, by the answer made for one whose labels do, and the other way round, and the
    memory read would be noted on one request alone."""
    from server.core import label_scope, request_work

    _ch([]).install(monkeypatch)

    async def caller(org: str, namespace: str) -> Caller:
        return Caller("writer", _CITING_CALLER.get())

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        # One scope of `n` for both callers; of `x`, only ann's reads set 7.
        reads = targets == ("x",) and _CITING_CALLER.get() == "ann"
        return LabelScope(targets=targets, shadows={"x~derived": (7,)} if reads else {})

    monkeypatch.setattr(namespace_worklist, "caller_on", caller)
    monkeypatch.setattr(label_scope, "_loader", loader)
    kind = worklist_rules.SKILL_EVIDENCE_CHANGED
    first_by, other = ("ann", "bob") if holder_first else ("bob", "ann")

    def started(who: str) -> tuple[asyncio.Task[NamespaceWorklistOutput], Any]:
        work = request_work.RequestWork()
        token = _CITING_CALLER.set(who)
        try:
            with request_work.bind(work):
                return asyncio.create_task(_call()), work
        finally:
            _CITING_CALLER.reset(token)

    async def scenario() -> list[tuple[str, NamespaceWorklistOutput, Any]]:
        (lister,) = _table(monkeypatch, _kind(kind), **{kind: _CitedRead(kind)}).values()
        calls = [(first_by, *started(first_by))]
        await lister.reading.wait()
        # The first caller asks again, then the other caller, while the first read runs.
        calls += [(first_by, *started(first_by)), (other, *started(other))]
        await _asked()
        lister.gate.set()
        return [(who, await task, work) for who, task, work in calls]

    for who, out, work in asyncio.run(scenario()):
        # A skill is listed exactly to the caller whose labels do not read the memory.
        assert _read_number(out, kind) == (0 if who == "ann" else 1), who
        # The memory read is noted on each request that read it, and on no other.
        assert work.labelled_noted is (who == "ann"), who
        assert bool(work.row_labels) is (who == "ann"), who


@pytest.mark.parametrize("moved", ["audience", "token", "org_host"])
def test_calls_of_one_caller_that_read_for_two_scopes_share_no_read(
    monkeypatch: pytest.MonkeyPatch, moved: str
) -> None:
    """Fails when the read of a kind outside `ANY_CALLER` is shared by two calls of one
    caller, with one role, principal and label scope of the worklist's namespace, whose
    reads differ elsewhere: one for `group:a` beside one for `group:b`, both narrowed; one
    under a token whose `namespaces` claim names `x` beside one under a token that names
    `n` alone; or one off an org host beside one on the org's host, where a token's
    `platform_admin` counts for nothing. The skill evidence kind judges a memory cited in
    `x` under the label scope of `x`, which only the first of each pair reads: the second
    would be told that the cited memory lives."""
    from server.auth import org_host, reach
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import label_scope
    from server.operations.base import Role

    _ch([]).install(monkeypatch)
    _as(monkeypatch, "writer")

    def reads_x() -> bool:
        if moved == "audience":
            bound = reach.current()
            return bound is not None and bound.audience.name == "a"
        if moved == "org_host":
            return not org_host.current()
        auth = current_auth()
        return auth is not None and "x" in auth.namespaces

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        # One scope of `n` for every call; of `x`, only the first of the pair reads set 7.
        reads = targets == ("x",) and reads_x()
        return LabelScope(targets=targets, shadows={"x~derived": (7,)} if reads else {})

    monkeypatch.setattr(label_scope, "_loader", loader)
    kind = worklist_rules.SKILL_EVIDENCE_CHANGED

    async def call(reads: bool) -> NamespaceWorklistOutput:
        if moved == "org_host":
            if not reads:
                org_host.bind("o")
            return await _call()
        if moved == "token":
            names = ("n", "x") if reads else ("n",)
            set_current_auth(
                AuthInfo(
                    subject="ann",
                    org="o",
                    namespaces=names,
                    roles=(Role.WRITER,),
                    is_service_account=False,
                )
            )
            return await _call()
        group = "a" if reads else "b"
        with reach.bound(reach.Reach(org="o", audience=reach.Audience("group", group, group))):
            assert reach.narrowed()
            return await _call()

    async def scenario() -> tuple[_CitedRead, list[NamespaceWorklistOutput]]:
        (lister,) = _table(monkeypatch, _kind(kind), **{kind: _CitedRead(kind)}).values()
        first = asyncio.create_task(call(True))
        await lister.reading.wait()
        # The first call's scope asks again, then the other scope, while the first read runs.
        later = [asyncio.create_task(call(reads)) for reads in (True, False)]
        await _asked()
        lister.gate.set()
        return lister, await asyncio.gather(first, *later)

    lister, answers = asyncio.run(scenario())
    # The skill is listed exactly to the call whose scope does not read the cited memory,
    # which read on its own.
    assert [_read_number(out, kind) for out in answers] == [0, 0, 1]
    assert lister.reads == 3


class _RowsNoted(_Numbered):
    """A numbered lister whose every read notes, for the request it runs under, what a
    read that serves `_CITED` through a mirror's check notes there: the row's label for
    the audit rows that name it, the row on the run's record of its reads and the mark
    that it read a mirror; and what its checks note: the platform grant that admitted the
    caller on `x`, the cut of `y` the audience made and a check it could not verify. Then
    it answers, or fails as its `fails` says."""

    async def __call__(
        self, org: str, namespace: str, limit: int, caller: Caller
    ) -> tuple[int, bool, list[Entry]]:
        from server.auth import fail_closed, reach
        from server.core import audit_label, request_work

        audit_label.note(_CITED)
        request_work.note_served_row("x~derived", label_set_id=7, reach_removed=[])
        assert request_work.mark_mirrored()
        request_work.note_platform_access("o", "x")
        reach.note_withheld("y")
        fail_closed.note_answered_unverified()
        return await super().__call__(org, namespace, limit, caller)


@pytest.mark.parametrize("fails", [False, True], ids=["answers", "fails"])
@pytest.mark.parametrize("any_caller", [False, True], ids=["per-caller", "any-caller"])
def test_every_call_a_shared_read_answers_notes_what_the_read_noted(
    monkeypatch: pytest.MonkeyPatch, any_caller: bool, fails: bool
) -> None:
    """Fails when what a lister's read notes stays with the request of the call the read
    runs under. Each other call it answers would leave its audit rows without the label of
    a row they name, its ledger row with the call's arguments, its run's record of reads
    without the row, so a write drawn from the answer would carry none of the row's labels,
    and its answer without `mirrored: true`. A call of the same caller, token and reach
    would also leave no `namespace.platform_access` audit row, no audience cut on its
    coverage and its `loom.read.audience` tick, and a ledger row counted as the client's.
    A read every caller shares ran its checks as another caller: a call that joined it
    notes the rows and the mark alone. A read that fails leaves its notes in each call
    too, as the call's own read would: it touched the rows."""
    from server.auth import reach
    from server.core import audit_label, label_scope, request_work
    from server.observability import metrics

    _ch([]).install(monkeypatch)
    subjects = iter(["ann", "ann", "bob"] if any_caller else ["ann"] * 3)

    async def caller(org: str, namespace: str) -> Caller:
        return Caller("writer", next(subjects))

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(namespace_worklist, "caller_on", caller)
    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(worklist_app, "ANY_CALLER", frozenset({"report"} if any_caller else ()))
    ticks: list[str] = []
    monkeypatch.setattr(metrics, "record_read_audience", ticks.append)
    group = reach.Reach(org="o", audience=reach.Audience("group", "g", "group:g"))

    async def call() -> tuple[NamespaceWorklistOutput, frozenset[str]]:
        with reach.bound(group), request_work.collect_served():
            return await _call(), reach.withheld_namespaces()

    def started() -> tuple[asyncio.Task[tuple[NamespaceWorklistOutput, frozenset[str]]], Any]:
        work = request_work.RequestWork()
        with request_work.bind(work):
            return asyncio.create_task(call()), work

    async def scenario() -> list[tuple[tuple[NamespaceWorklistOutput, frozenset[str]], Any]]:
        lister = _RowsNoted("report", fails=(2,) if fails else ())
        _table(monkeypatch, _kind("report"), report=lister)
        calls = [started()]
        await lister.reading.wait()
        # Two calls ask while the first read runs: the read after it answers both, under
        # the request of the call that asked first.
        calls += [started(), started()]
        await _asked()
        lister.gate.set()
        answers = [(await task, work) for task, work in calls]
        assert lister.reads == 2
        return answers

    label = audit_label.label_of(_CITED)
    for n, ((out, withheld), work) in enumerate(asyncio.run(scenario())):
        if fails and n:
            assert [(k.kind, k.cause) for k in out.not_listed] == [("report", "unavailable")]
        else:
            assert _read_number(out) == min(n + 1, 2)
        assert work.labelled_noted, n
        assert work.row_labels == {
            ("o", "x", "cited"): [label],
            ("o", "x", _CITED["memory_id"]): [label],
        }, n
        assert (work.served.namespaces, work.served.label_sets) == (
            {"x"},
            {("x~derived", 7)},
        ), n
        assert work.mirror_marked, n
        # The checks' notes: in each call of one caller, and in a call that joined a read
        # every caller shares only when it started the read.
        checks = not any_caller or n < 2
        assert work.platform_access == ({("o", "x")} if checks else set()), n
        assert withheld == ({"y"} if checks else frozenset()), n
        assert work.answered_unverified is checks, n
    # Each call whose coverage names the cut ticks `withheld` as its block ends.
    assert ticks == ["withheld"] * (2 if any_caller else 3)


class _ChecksY(_Numbered):
    """A numbered lister whose every read first checks the label namespace `y`, as a
    lister of rows labelled in `y` does: through the gate's check
    (`namespace_labels._admission`) or through the request's label scope of `y`."""

    def __init__(self, kind: str, via: str) -> None:
        super().__init__(kind)
        self.via = via

    async def __call__(
        self, org: str, namespace: str, limit: int, caller: Caller
    ) -> tuple[int, bool, list[Entry]]:
        from server.auth import namespace_labels
        from server.core import label_scope

        if self.via == "gate":
            await namespace_labels._admission(org, {"y"})
        else:
            await label_scope.scope(org, ["y"])
        return await super().__call__(org, namespace, limit, caller)


@pytest.mark.parametrize("via", ["gate", "scope"])
def test_a_call_that_joins_a_shared_read_notes_a_cut_its_starter_checked_before(
    monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    """Fails when a shared read of a kind read per caller answers a check from the request
    of the call it runs under, which that call made for an earlier kind, and notes the
    audience's cut only where the check ran: the gate's check of `y` the request holds
    (`_Verdict.withheld`), or its label scope of `y` (`LabelScope.withheld`). The read
    would note no cut, and a call of the same token that joined it would name none on its
    coverage and tick no `withheld` for it, though its own read would have."""
    from server.auth import authz, namespace_labels, reach
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import label_scope
    from server.observability import metrics
    from server.operations.base import Role

    _ch([]).install(monkeypatch)
    _as(monkeypatch, "writer")
    monkeypatch.setattr(worklist_app, "ANY_CALLER", frozenset())
    checked: list[str] = []

    async def row_reach(org: str, namespace: str) -> bool:
        # The gate's audience step: the caller reads `namespace`, the audience does not.
        checked.append(namespace)
        reach.note_withheld(namespace)
        return False

    async def facts(org: str, names: Iterable[str]) -> dict[str, Any]:
        return {name: namespace_labels.NamespaceLabelFacts() for name in names}

    async def built(reads: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        if targets == ("y",):
            await namespace_labels._admission(org, {"y"})
        return LabelScope(targets=targets)

    async def removals(org: str) -> None:
        return None

    async def shadows(org: str, scope: LabelScope, **kw: Any) -> LabelScope:
        return scope

    async def plain(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "_scope", built)
    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "_with_shadows", shadows)
    loader = namespace_labels.request_scope if via == "scope" else plain
    monkeypatch.setattr(label_scope, "_loader", loader)
    ticks: list[str] = []
    monkeypatch.setattr(metrics, "record_read_audience", ticks.append)
    group = reach.Reach(org="o", audience=reach.Audience("group", "g", "group:g"))
    token = AuthInfo(
        subject="ann",
        org="o",
        namespaces=("n", "y"),
        roles=(Role.WRITER,),
        is_service_account=False,
    )

    async def call(kinds: list[str]) -> tuple[NamespaceWorklistOutput, frozenset[str]]:
        set_current_auth(token)
        with reach.bound(group):
            return await _call(kinds=kinds, count_only=True), reach.withheld_namespaces()

    async def scenario() -> list[tuple[NamespaceWorklistOutput, frozenset[str]]]:
        earlier, shared = _ChecksY("correction", via), _ChecksY("report", via)
        earlier.gate.set()
        _table(
            monkeypatch,
            _kind("correction"),
            _kind("report"),
            correction=earlier,
            report=shared,
        )
        first = asyncio.create_task(call(["report"]))
        await shared.reading.wait()
        # While the first read runs, a call counts a kind that checks `y` before it asks
        # for the shared kind, then a call asks for the shared kind alone: the read after
        # the first answers both, under the request of the call that counted both kinds.
        starter = asyncio.create_task(call(["correction", "report"]))
        # Its earlier kind's read has checked `y`.
        await earlier.reading.wait()
        await _asked()
        joiner = asyncio.create_task(call(["report"]))
        await _asked()
        shared.gate.set()
        answers = await asyncio.gather(first, starter, joiner)
        assert shared.reads == 2
        return list(answers)

    answers = asyncio.run(scenario())
    assert [_read_number(out) for out, _ in answers] == [1, 2, 2]
    # The gate checked `y` once in each request that read: the shared read took the
    # starter's check.
    assert checked == ["y", "y"]
    for n, (_, withheld) in enumerate(answers):
        assert withheld == {"y"}, n
    assert ticks == ["withheld"] * 3


class _Unread:
    """A caller whose role and subject no lister may read."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the lister read its caller's {name}")


def test_a_lister_whose_read_every_caller_shares_never_reads_its_caller(
    monkeypatch: pytest.MonkeyPatch,
    under_stewardship: list[StewardshipItem],
    disputed: _DisputeRead,
    skill_acts: list[dict[str, Any]],
    open_reports: list[dict[str, Any]],
    drafts: _DraftReads,
    operation_drafts: _DraftReads,
    contradicted: list[dict[str, Any]],
    suites_with_drafts: list[dict[str, Any]],
    decision_queue: _DecisionQueue,
    slack_sources: _SlackSources,
    entity_suggestions: list[tuple[str, int, datetime]],
    answer_reports: list[dict[str, Any]],
) -> None:
    """Fails when a kind is named in `ANY_CALLER` and its lister reads the caller: the
    answer made for one caller would be served to another."""
    assert set(worklist_app.LISTERS) >= worklist_app.ANY_CALLER
    answer_reports.append(
        {"run_id": "assistant-" + "a" * 32, "labeler": "ada", "label": "wrong", "ts": AT}
    )
    slack_sources.waiting("eng-slack", "C0API")
    slack_sources.proposed("ops-slack", "C0OPS")
    entity_suggestions.append(("person", 4, AT))
    drafts.rows.append(_draft(1))
    operation_drafts.rows.append(_operation_draft(1))
    decision_queue.keys.append(_decision_key(1))
    suites_with_drafts.append({"suite": "billing", "pending": 2, "oldest_at": AT})
    contradicted.extend(_contradiction(who) for who in ("human:ann", "human:bo"))
    monkeypatch.setattr(user_corrections_worklist.reads, "served_heads_holding", _served_heads)
    under_stewardship.append(_steward_item("policy/refunds", "overdue"))
    disputed.disputes = [_dispute("refund")]
    skill_acts.append(_act("triage", 1, "save", 1))
    open_reports.append(
        {
            "report_id": "r-1",
            "kind": "incorrect",
            "state": "open",
            "target_kind": "memory",
            "target_key": "policy/refunds",
            "target_copy": "",
            "created_at": AT,
        }
    )

    async def scenario() -> dict[str, int]:
        return {
            kind: (await worklist_app.LISTERS[kind]("o", "n", 5, cast(Caller, _Unread())))[0]
            for kind in sorted(worklist_app.ANY_CALLER)
        }

    assert asyncio.run(scenario()) == {
        "accountable_person_needed": 0,
        "answer_report": 1,
        "channel_pending_notice": 1,
        "channel_proposed": 1,
        "observed_waiting": 0,
        "acknowledgement_due": 0,
        "declaration_due": 0,
        "curator_draft": 1,
        "decision_orphaned": 0,
        "definition_dispute": 1,
        "document_draft": 0,
        "entity_suggestion": 1,
        "extractor_audit_due": 0,
        "live_operation": 1,
        "report": 1,
        "review": 1,
        "skill_draft": 1,
        "stale_section": 0,
        "suite_draft": 1,
        "user_contradicted": 1,
    }


def test_a_call_that_reads_sequentially_shares_no_read_with_one_that_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call that reads sequentially, as one that waited at the barrier
    does, is answered by the read of a call that does not: on a replica that has not
    received the write the call waited for, that read misses it."""
    _ch([]).install(monkeypatch)

    async def scenario() -> tuple[_Numbered, list[NamespaceWorklistOutput]]:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Numbered("report")).values()
        first = asyncio.create_task(_call())
        await lister.reading.wait()
        # The same call twice: one beside the first, one that reads sequentially.
        plain = asyncio.create_task(_call())
        with sequential_reads():
            behind = asyncio.create_task(_call())
        await _asked()
        # The sequential call read at once; the plain one waits for the read after the first.
        assert (lister.reads, lister.running) == (2, 1)
        lister.gate.set()
        return lister, await asyncio.gather(first, plain, behind)

    lister, answers = asyncio.run(scenario())
    assert lister.sequential == [False, True, False]
    assert [_read_number(out) for out in answers] == [1, 3, 2]


def test_a_cancelled_call_leaves_the_read_to_the_calls_that_share_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read is cancelled with one of the calls it answers, running or not
    yet started, or when the calls that share it are cancelled or never answered."""
    _ch([]).install(monkeypatch)

    async def scenario() -> list[NamespaceWorklistOutput]:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Numbered("report")).values()
        # Two calls share the first read and three the read after it.
        pair = [asyncio.create_task(_call()) for _ in range(2)]
        await lister.reading.wait()
        later = [asyncio.create_task(_call()) for _ in range(3)]
        await _asked()
        left = [pair[0], later[0]]
        for call in left:
            call.cancel()
        await asyncio.wait(left)
        assert all(call.cancelled() for call in left)
        await _asked()
        # The first read still runs, and the next has not started beside it.
        assert (lister.reads, lister.running, lister.stopped) == (1, 1, [])
        lister.gate.set()
        return await asyncio.gather(pair[1], *later[1:])

    assert [_read_number(out) for out in asyncio.run(scenario())] == [1, 2, 2]
    assert (worklist_app._next, worklist_app._running) == ({}, {})
    assert worklist_app._waiting == {}


def test_a_read_every_call_has_left_is_cancelled_and_holds_no_later_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read goes on after the only call it answers was cancelled, when the
    next call waits for it, or when a call that asks after the cancellation is
    cancelled with a read that had not started."""
    _ch([]).install(monkeypatch)

    async def scenario() -> list[NamespaceWorklistOutput]:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Numbered("report")).values()
        lone = asyncio.create_task(_call())
        await lister.reading.wait()
        # A second call waits for the read after the lone call's, and leaves too.
        queued = asyncio.create_task(_call())
        await _asked()
        queued.cancel()
        lone.cancel()
        # Asked in the same turn of the loop as the cancellations, before either read
        # has stopped: neither read answers it.
        after = asyncio.create_task(_call())
        await asyncio.wait([lone, queued])
        assert lone.cancelled() and queued.cancelled()
        await _asked()
        # The lone call's read stopped with its gate still shut.
        assert lister.stopped == [1]
        return [await after, await _call()]

    assert [_read_number(out) for out in asyncio.run(scenario())] == [2, 3]
    assert (worklist_app._next, worklist_app._running) == ({}, {})
    assert worklist_app._waiting == {}


def test_a_shared_read_that_fails_is_unavailable_in_each_call_that_shared_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call that shared a failed read is answered a count, when the failure
    fails a whole call, or when the read after a failed one is not run."""
    _ch([]).install(monkeypatch)

    async def scenario() -> list[NamespaceWorklistOutput]:
        listers = _table(monkeypatch, _kind("report"), report=_Numbered("report", fails=(1, 2)))
        first = asyncio.create_task(_call())
        await listers["report"].reading.wait()
        later = [asyncio.create_task(_call()) for _ in range(3)]
        await _asked()
        listers["report"].gate.set()
        return [*await asyncio.gather(first, *later), await _call()]

    *failed, after = asyncio.run(scenario())
    for out in failed:
        assert [(n.kind, n.cause, n.code) for n in out.not_listed] == [
            ("report", "unavailable", "OVERLOADED")
        ]
        assert [k.kind for k in out.kinds] == READER_ROWS
    assert (_read_number(after), after.not_listed) == (3, [])


class _Noting(_Numbered):
    """A numbered lister whose every read notes that it could not read the stamps of
    the namespace's copies, as the report lister's read of them does."""

    async def __call__(
        self, org: str, namespace: str, limit: int, caller: Caller
    ) -> tuple[int, bool, list[Entry]]:
        degradations.partial("knowledge", "copy_stamps_unread")
        return await super().__call__(org, namespace, limit, caller)


UNREAD = "knowledge: copy_stamps_unread"


async def _noted_call() -> tuple[NamespaceWorklistOutput, list[str]]:
    """A call under a note list of its own, as a transport binds one a request: its
    answer and the notes its response carries."""
    degradations.begin()
    out = await _call()
    return out, degradations.current()


def test_every_call_a_shared_read_answers_carries_the_reads_notes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a note a lister's read made reaches only the call the read was started
    for: a call that joined the read is answered its entries with no word that they are
    fewer than the whole."""
    _ch([]).install(monkeypatch)

    async def scenario() -> list[tuple[NamespaceWorklistOutput, list[str]]]:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Noting("report")).values()
        # Two calls share the first read and two the read after it.
        pair = [asyncio.create_task(_noted_call()) for _ in range(2)]
        await lister.reading.wait()
        later = [asyncio.create_task(_noted_call()) for _ in range(2)]
        await _asked()
        lister.gate.set()
        answers = await asyncio.gather(*pair, *later)
        assert lister.reads == 2
        return answers

    answers = asyncio.run(scenario())
    assert [_read_number(out) for out, _notes in answers] == [1, 1, 2, 2]
    # Each call's own list names the note, once.
    assert [notes for _out, notes in answers] == [[UNREAD]] * 4


def test_a_call_gets_a_shared_reads_notes_after_the_call_that_started_it_was_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the notes of a read stay with the request it was started under: that
    call was cancelled, and the call the read still answers gets none."""
    _ch([]).install(monkeypatch)

    async def scenario() -> tuple[NamespaceWorklistOutput, list[str]]:
        (lister,) = _table(monkeypatch, _kind("report"), report=_Noting("report")).values()
        started, joined = (asyncio.create_task(_noted_call()) for _ in range(2))
        await lister.reading.wait()
        started.cancel()
        await asyncio.wait([started])
        assert started.cancelled() and lister.stopped == []
        lister.gate.set()
        return await joined

    out, notes = asyncio.run(scenario())
    assert (_read_number(out), notes) == (1, [UNREAD])


def test_the_notes_of_a_shared_read_that_fails_are_dropped_with_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call is answered a note of a read that gave it no entries: the kind
    is unavailable in each call the read answers, and that is the one note of each."""
    _ch([]).install(monkeypatch)

    async def scenario() -> list[tuple[NamespaceWorklistOutput, list[str]]]:
        listers = _table(monkeypatch, _kind("report"), report=_Noting("report", fails=(1,)))
        pair = [asyncio.create_task(_noted_call()) for _ in range(2)]
        await listers["report"].reading.wait()
        listers["report"].gate.set()
        return await asyncio.gather(*pair)

    for out, notes in asyncio.run(scenario()):
        assert [(n.kind, n.cause) for n in out.not_listed] == [("report", "unavailable")]
        assert notes == ["namespace.worklist: kind_unavailable (report)"]


class _Gated(_Lister):
    """A stale-section lister that answers every read the one list `listed`, after the
    read has started (`reading`) and `gate` is open."""

    def __init__(self, listed: list[Entry]) -> None:
        super().__init__("stale_section")
        self.listed = listed
        self.reading, self.gate = asyncio.Event(), asyncio.Event()

    async def __call__(
        self, org: str, namespace: str, limit: int, caller: Caller
    ) -> tuple[int, bool, list[Entry]]:
        await super().__call__(org, namespace, limit, caller)
        self.reading.set()
        await self.gate.wait()
        return len(self.listed), False, self.listed


def test_each_call_a_shared_read_answers_is_masked_for_its_own_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the masked label of a stale section, or the masked change note or
    cleared section of its open draft, is written into the entries a shared read holds,
    which are no longer as the lister read them once the call that masks is answered, or
    when the call of a request that reads the field class, which the same read answers,
    is served one of them `masked`."""
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "viewer")
    world = classed_world(
        monkeypatch, [Declaration("n", "customer", "customer_id", "facet:plans/customer")]
    )
    world.value("guides/1.md", "ACME-7", ns="n")
    # Whether a call's request reads the class, which the call sets. The classes of the
    # one that does are read once the other call is answered.
    reads_class: contextvars.ContextVar[bool] = contextvars.ContextVar("reads_class")
    answered = asyncio.Event()

    async def held(org: str, namespace: str) -> Held:
        if not reads_class.get():
            return Held(False)
        await answered.wait()
        return Held(False, frozenset({"customer_id"}))

    monkeypatch.setattr(field_access, "held", held)
    # The entry the read answers holds an open draft, with a change note and a cleared
    # section that spell the value.
    label, note = "Plans > ACME-7 renewal", "Renames the ACME-7 plan"
    draft = OpenDraft(
        namespace="n",
        source_uri="guides/1.md",
        draft_id=str(uuid.UUID(int=1)),
        author="process:ci-bot",
        drafted_from="",
        session_id="s-1",
        age_s=7200,
        base_revision=6,
        change_note=note,
        bytes_delta=312,
        clears=(("m-1", label),),
    )
    entry = dataclasses.replace(
        _entry("stale_section", 1), target_key="guides/1.md", label=label, open_drafts=(draft,)
    )
    listed = [entry]

    def as_read() -> bool:
        drafts = [(d is draft, d.change_note, d.clears) for d in entry.open_drafts or ()]
        return [(e is entry, e.label) for e in listed] == [(True, label)] and drafts == [
            (True, note, (("m-1", label),))
        ]

    async def call(reads: bool) -> list[list[str]]:
        """The texts of each entry the call is served: its label, then the change note
        and the cleared section of its open draft."""
        reads_class.set(reads)
        return [
            [e.label, *(t for d in e.open_drafts or [] for t in (d.change_note, *d.clears_marks))]
            for e in (await _call()).entries
        ]

    async def scenario() -> tuple[_Gated, list[list[list[str]]]]:
        (lister,) = _table(
            monkeypatch, _kind("stale_section"), stale_section=_Gated(listed)
        ).values()
        hidden, read = (asyncio.create_task(call(reads)) for reads in (False, True))
        await lister.reading.wait()
        # Both calls wait for the one read.
        assert list(worklist_app._waiting.values()) == [2]
        lister.gate.set()
        masked = await hidden
        # The other call is still in flight, and the entries it shares are as read.
        assert not read.done() and as_read()
        answered.set()
        return lister, [masked, await read]

    lister, texts = asyncio.run(scenario())
    assert len(lister.limits) == 1
    shown = "Plans > masked renewal"
    assert texts == [[[shown, "Renames the masked plan", shown]], [[label, note, label]]]
    assert as_read()
    # The call that masks counts its three texts.
    assert world.counted == [("customer_id", "outline", 3)]


def test_a_kind_with_no_lister_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _table(monkeypatch, _kind("report"))
    _ch([]).install(monkeypatch)
    out = _run()
    assert [(n.kind, n.cause, n.code) for n in out.not_listed] == [
        ("report", "unavailable", "INTERNAL_ERROR")
    ]
    assert [k.kind for k in out.kinds] == READER_ROWS


def test_kinds_lists_only_the_named_kinds_and_counts_every_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listers = _table(
        monkeypatch,
        _kind("report"),
        _kind("review"),
        report=_Lister("report", total=7),
        review=_Lister("review", total=1),
    )
    ranked = [
        _row("conflict", 1, total=5, served=2),
        _row("proposal", 2, total=3),
        _row("proposal", 3, total=3),
    ]
    ch = _ch(ranked).install(monkeypatch)
    # A name given twice counts once.
    out = _run(kinds=["proposal", "report", "proposal"], limit=2)
    assert [(k.kind, k.total, k.truncated) for k in out.kinds] == [
        ("conflict", 5, True),
        ("evidence_changed", 0, False),
        ("stale_verification", 0, False),
        ("proposal", 3, True),
        ("report", 7, True),
        ("review", 1, False),
    ]
    assert [(i.kind, i.memory_id) for i in out.items] == [
        ("proposal", _id(2)),
        ("proposal", _id(3)),
    ]
    assert [e.kind for e in out.entries] == ["report", "report"]
    assert out.unknown_kinds == []
    # A row kind is listed, so the statement keeps the call's limit; the rows of the kind
    # that was not named are dropped before the usage read.
    assert ch.statements(RANKING)[0].params["lim"] == 2
    assert ch.statements(USAGE)[0].params["ids"] == [_id(2), _id(3)]
    # A kind that was not named is counted with a limit of 0.
    assert (listers["report"].limits, listers["review"].limits) == ([2], [0])
    # The conflict that was not listed was served: the namespace records served reads.
    assert (out.served_recorded, out.served_total) == (True, 2)
    # The run read names the keys of the listed rows alone.
    assert ch.statements(RUNS)[0].params["keys"] == ["k2", "k3"]


def test_an_empty_kinds_lists_nothing_and_counts_every_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listers = _table(monkeypatch, _kind("report"), report=_Lister("report", total=7))
    ranked = [_row("conflict", 1, total=5), _row("proposal", 2, total=3)]
    ch = _ch(ranked).install(monkeypatch)
    out = _run(kinds=[], limit=50)
    assert [(k.kind, k.total) for k in out.kinds] == [
        ("conflict", 5),
        ("evidence_changed", 0),
        ("stale_verification", 0),
        ("proposal", 3),
        ("report", 7),
    ]
    assert (out.items, out.entries, out.not_listed, out.unknown_kinds) == ([], [], [], [])
    # One row a kind carries the kind's whole count; no row is listed, so no usage read.
    assert ch.statements(RANKING)[0].params["lim"] == 1
    assert ch.statements(USAGE) == []
    assert listers["report"].limits == [0]
    # No ranked row was served: the sum still tells whether the namespace records any.
    assert len(ch.statements(SERVED_SUM)) == 1 and out.served_recorded is False


def test_an_unknown_kind_name_is_skipped_and_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    # An admin lists every kind of the table.
    _as(monkeypatch, "admin")
    ch = _ch([_row("conflict", 1), _row("proposal", 2)]).install(monkeypatch)
    out = _run(kinds=["later_kind", "conflict", "later_kind", "other"])
    assert out.unknown_kinds == ["later_kind", "other"]
    assert [i.kind for i in out.items] == ["conflict"]
    assert [k.kind for k in out.kinds] == [k.kind for k in KINDS]
    # Only unknown names: nothing is listed and every kind is counted.
    out = _run(kinds=["later_kind"])
    assert (out.items, out.unknown_kinds) == ([], ["later_kind"])
    assert [(k.kind, k.total) for k in out.kinds] == [
        ("conflict", 1),
        ("definition_dispute", 0),
        ("user_contradicted", 0),
        ("misleading_memory", 0),
        ("evidence_changed", 0),
        ("upstream_changed", 0),
        ("entity_suggestion", 0),
        ("stale_section", 0),
        ("stale_term", 0),
        ("skill_evidence_changed", 0),
        ("report", 0),
        ("answer_report", 0),
        ("stale_verification", 0),
        ("review", 0),
        ("discussion_decision", 0),
        ("decision_owner_inactive", 0),
        ("decision_orphaned", 0),
        ("decision_owner_unadmitted", 0),
        ("proposal", 1),
        ("link_suggestion", 0),
        ("change_request", 0),
        ("duplicate", 0),
        ("learning", 0),
        ("curator_draft", 0),
        ("live_operation", 0),
        ("skill_draft", 0),
        ("document_draft", 0),
        ("suite_draft", 0),
        ("extractor_audit_due", 0),
        ("channel_pending_notice", 0),
        ("channel_proposed", 0),
        ("observed_waiting", 0),
        ("accountable_person_needed", 0),
        ("acknowledgement_due", 0),
        ("declaration_due", 0),
        ("question", 0),
        ("correction", 0),
        ("labelled_output", 0),
        ("publication_requested", 0),
        ("publication_declined", 0),
        ("label_item_gone", 0),
        ("kept_person_inactive", 0),
        ("names_replaced", 0),
    ]
    assert ch.statements(RANKING)[1].params["lim"] == 1


def test_a_row_item_keeps_every_field_it_had_and_none_is_null() -> None:
    # The fields a released typed client requires of an item, with the two that may be
    # null. A field renamed, dropped or made nullable breaks that client.
    required = {
        "kind": str,
        "memory_key": str,
        "memory_id": str,
        "version": int,
        "agent": str,
        "user_id": str,
        "session_id": str,
        "source_class": str,
        "sensitivity": str,
        "updated_at": datetime,
        "served_count": int,
        "served_agents": int,
        "last_served_at": datetime | None,
        "used_count": int,
        "harm_count": int,
    }
    optional = {
        "verified_by": (str, ""),
        "verified_at": (datetime | None, None),
        "state": (str, ""),
        "steward": (str | None, ""),
        "responsible": (str | None, ""),
        "steward_problem": (str | None, ""),
        "runs": (int | None, None),
        "runs_examined": (int | None, None),
        "runs_readable": (int | None, None),
        "grades": (dict[str, int] | None, None),
        "runs_sampled": (bool | None, None),
        "memory_type": (str, ""),
        "origin": (Origin | None, None),
        "check_flags": (list[CheckFlagOut] | None, None),
        "confirmation": (Confirmation | None, None),
        "decision_maker": (str | None, None),
        "decision_maker_basis": (Basis | None, None),
        "owner": (str | None, None),
        "owner_basis": (Basis | None, None),
        "due": (date | None, None),
        "due_basis": (Basis | None, None),
        "kind_state": (KindState | None, None),
    }
    fields = WorklistItem.model_fields
    assert set(fields) == set(required) | set(optional)
    for name, annotation in required.items():
        assert (fields[name].annotation, fields[name].is_required()) == (annotation, True), name
    for name, (annotation, default) in optional.items():
        assert (fields[name].annotation, fields[name].default) == (annotation, default), name
    # An answer of a build that names no entry, kind not listed or unknown name parses.
    old = {
        "org": "o",
        "namespace": "n",
        "computed_at": AT,
        "window_days": 30,
        "kinds": [
            {
                "kind": "conflict",
                "total": 0,
                "truncated": False,
                "reason": "r",
                "settle_op": "conflicts.resolve",
                "settle_role": "admin",
            }
        ],
        "items": [],
        "served_recorded": False,
        "served_covers": "c",
    }
    parsed = NamespaceWorklistOutput.model_validate(old)
    assert (parsed.entries, parsed.not_listed, parsed.unknown_kinds) == ([], [], [])
    assert (parsed.kinds[0].listing_role, parsed.kinds[0].capped) == ("viewer", False)
    # What that build did not read is absent, never a zero.
    assert (parsed.runs_evidence, parsed.served_total) == (None, None)


@pytest.mark.parametrize(("auth_required", "listed"), [(False, True), (True, False)])
def test_a_call_with_no_principal_lists_an_admin_kind_only_where_auth_is_off(
    monkeypatch: pytest.MonkeyPatch, auth_required: bool, listed: bool
) -> None:
    from server.settings import settings

    listers = _table(monkeypatch, _kind("review", "admin"), review=_Lister("review"))
    _ch([]).install(monkeypatch)
    monkeypatch.setattr(namespace_worklist, "current_auth", lambda: None)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: auth_required)
    out = _run()
    assert ("review" in [k.kind for k in out.kinds]) is listed
    assert ([n.cause for n in out.not_listed] == ["role"]) is not listed
    assert (listers["review"].limits == [10]) is listed


@pytest.mark.parametrize("held", ["viewer", "writer", "admin"])
def test_the_callers_role_is_the_highest_the_gate_admits(
    monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    from server.auth.authz import CachedGate
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    auth = AuthInfo(
        subject="ann", org="o", namespaces=("n",), roles=(Role.VIEWER,), is_service_account=False
    )
    asked: list[tuple[str, str]] = []

    async def admits(self: Any, namespace: str, role: Role) -> bool:
        assert (self.auth, self.org) == (auth, "o")
        asked.append((namespace, role.name.lower()))
        return role <= Role[held.upper()]

    monkeypatch.setattr(namespace_worklist, "current_auth", lambda: auth)
    monkeypatch.setattr(CachedGate, "admits", admits)
    assert asyncio.run(namespace_worklist.caller_on("o", "n")) == Caller(held, "ann")
    # The gate is asked, the highest role first: a claim alone names no role.
    assert asked[0] == ("n", "admin") and all(ns == "n" for ns, _ in asked)


def test_sections_follow_the_kind_table_and_a_row_is_listed_once_per_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An admin lists every kind of the table.
    _as(monkeypatch, "admin")
    # The statement orders by served reads across kinds, so the kinds arrive mixed.
    verified = {"verified_by": "human:alice", "verified_at": AT}
    ranked = [
        _row("proposal", 1, total=2, served=9),
        _row("conflict", 2, total=2, served=5),
        # A conflicted row whose verification went stale is one row of each kind.
        _row("stale_verification", 2, total=2, served=5, **verified),
        _row("proposal", 3, total=2),
        _row("stale_verification", 5, total=2, **verified),
        _row("conflict", 4, total=2),
    ]
    _ch(ranked).install(monkeypatch)
    out = _run()
    table = [k.kind for k in KINDS]
    assert [k.kind for k in out.kinds] == table
    assert table == [
        "conflict",
        "definition_dispute",
        "user_contradicted",
        "misleading_memory",
        "evidence_changed",
        "upstream_changed",
        "entity_suggestion",
        "stale_section",
        "stale_term",
        "skill_evidence_changed",
        "report",
        "answer_report",
        "stale_verification",
        "review",
        "discussion_decision",
        "decision_owner_inactive",
        "decision_orphaned",
        "decision_owner_unadmitted",
        "proposal",
        "link_suggestion",
        "change_request",
        "duplicate",
        "learning",
        "curator_draft",
        "live_operation",
        "skill_draft",
        "document_draft",
        "suite_draft",
        "extractor_audit_due",
        "channel_pending_notice",
        "channel_proposed",
        "observed_waiting",
        "accountable_person_needed",
        "acknowledgement_due",
        "declaration_due",
        "question",
        "correction",
        "labelled_output",
        "publication_requested",
        "publication_declined",
        "label_item_gone",
        "kept_person_inactive",
        "names_replaced",
    ]
    assert [(i.kind, i.memory_id) for i in out.items] == [
        ("conflict", _id(2)),
        ("conflict", _id(4)),
        ("stale_verification", _id(2)),
        ("stale_verification", _id(5)),
        ("proposal", _id(1)),
        ("proposal", _id(3)),
    ]
    assert len({(i.kind, i.memory_id) for i in out.items}) == len(out.items)
    # Who verified and when are the row's, under any kind; empty and null when never.
    assert [(i.verified_by, i.verified_at) for i in out.items] == [
        ("", None),
        ("", None),
        ("human:alice", AT),
        ("human:alice", AT),
        ("", None),
        ("", None),
    ]
    by_kind = {k.kind: k for k in out.kinds}
    assert (by_kind["conflict"].settle_op, by_kind["conflict"].settle_role) == (
        "conflicts.resolve",
        "admin",
    )
    # An admin decides a proposal; the reason names the writer that decides its own
    # session memories where the namespace is its own.
    assert (by_kind["proposal"].settle_op, by_kind["proposal"].settle_role) == (
        "memory.proposal_decide",
        "admin",
    )
    stale = by_kind["stale_verification"]
    assert (stale.settle_op, stale.settle_role) == ("memory.verify", "writer")
    # "stale" alone names a stale code link elsewhere: the reason says what went stale.
    assert "verification" in stale.reason
    # No item is under stewardship here: none is an entry.
    assert (out.entries, out.not_listed, out.unknown_kinds) == ([], [], [])


# The request's scope of the namespace, as its caller loads it from label_scope.
_LABEL = LabelScope(targets=("n",))


def test_the_kind_table_and_its_predicates_name_the_same_kinds() -> None:
    # A predicate for each kind of memory rows but the changed-evidence kind, and for no
    # other, in the table's order.
    static = [k.kind for k in KINDS if k.row and k.kind != EVIDENCE_CHANGED]
    assert static == list(worklist_store.KIND_SQL)
    assert EVIDENCE_CHANGED in ROWS
    sql = worklist_store._statement(_LABEL, {}, "")
    for kind, predicate in worklist_store.KIND_SQL.items():
        assert f"if({predicate}, '{kind}', '')" in sql
        # A predicate that holds an OR of its own is one operand of the filter.
        assert f"({predicate})" in sql.split("tombstoned_at IS NULL", 1)[1]
    assert EVIDENCE_CHANGED not in sql
    # The changed-evidence kind's predicate is rendered from the lists of rows a call
    # binds: one operand of the filter, whatever the number of lists.
    sql = worklist_store._statement(_LABEL, {}, "", ["evidence_rows_0", "evidence_rows_1"])
    named = " OR ".join(
        "(memory_id, namespace, agent, user_id, session_id, memory_key) IN "
        f"{{evidence_rows_{n}:Array(Tuple(UUID, String, String, String, String, String))}}"
        for n in (0, 1)
    )
    assert f"if({named}, '{EVIDENCE_CHANGED}', '')" in sql
    assert f"({named})" in sql.split("tombstoned_at IS NULL", 1)[1]


def test_validate_and_the_worklist_share_one_stale_predicate() -> None:
    hashes = (
        "verified_sha256 = '' OR content_sha256 IN ('', '0') OR verified_sha256 != content_sha256"
    )
    assert trust.STALE_SQL == f"verified_by != '' AND ({hashes})"
    kind = worklist_store.KIND_SQL["stale_verification"]
    assert kind == f"status IN ('active', 'conflicted') AND {trust.STALE_SQL}"
    check = namespace_validate._CHECKS["stale_verification"][2]
    assert f"AND {trust.STALE_SQL}" in " ".join(check.split())
    # Neither module spells a hash column of its own: a second copy of the predicate
    # would let the two reads disagree on which rows are stale.
    for module in (worklist_store, namespace_validate):
        assert "verified_sha256" not in inspect.getsource(module), module.__name__


def test_truncated_is_total_over_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Two listed of five conflicts; two listed of two proposals.
    ranked = [
        _row("conflict", 1, total=5),
        _row("conflict", 2, total=5),
        _row("proposal", 3, total=2),
        _row("proposal", 4, total=2),
    ]
    ch = _ch(ranked).install(monkeypatch)
    out = _run(limit=2)
    by_kind = {k.kind: k for k in out.kinds}
    assert (by_kind["conflict"].total, by_kind["conflict"].truncated) == (5, True)
    # As many listed as the limit, and none left out.
    assert (by_kind["proposal"].total, by_kind["proposal"].truncated) == (2, False)
    assert ch.statements(RANKING)[0].params["lim"] == 2


def test_served_recorded_is_true_exactly_when_served_total_is_above_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `served_recorded` is read from the listed rows, when the sum is skipped
    on a call that lists a served row or no row, or when `served_total` is a listed
    row's count."""
    # An admin lists every kind of the table.
    _as(monkeypatch, "admin")
    # The namespace's reads are more than the listed keys'.
    ranked = [_row("conflict", 1), _row("proposal", 2, served=3)]
    ch = _ch(ranked, served=40).install(monkeypatch)
    out = _run()
    assert (out.served_recorded, out.served_total) == (True, 40)
    assert len(ch.statements(SERVED_SUM)) == 1

    # No listed row was served, and the namespace recorded no served read.
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    out = _run()
    assert (out.served_recorded, out.served_total) == (False, 0)
    assert len(ch.statements(SERVED_SUM)) == 1

    # No listed row was served, but another key of the namespace was.
    ch = _ch([_row("conflict", 1)], served=1).install(monkeypatch)
    out = _run()
    assert (out.served_recorded, out.served_total) == (True, 1)

    # An empty list is summed too, and reads no receipt.
    ch = _ch([]).install(monkeypatch)
    out = _run()
    assert (out.items, out.entries, out.served_recorded, out.served_total) == ([], [], False, 0)
    assert [k.total for k in out.kinds] == [0] * len(KINDS)
    assert len(ch.statements(SERVED_SUM)) == 1 and ch.statements(RUNS) == []
    assert (out.runs_evidence, out.graded_covers) == ("recorded", GRADED_COVERS)
    assert (out.fallback_steward, out.fallback_problem) == ("", "")


def test_the_window_is_bound_as_a_utc_day_and_the_usage_read_names_the_listed_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worklist_app, "naive_utc_now", lambda: datetime(2026, 3, 10, 23, 59, 59))
    usage = [{"namespace": "n", "mid": _id(1), "used": 4, "harm": 1}]
    ch = _ch([_row("conflict", 1), _row("conflict", 2)], usage=usage).install(monkeypatch)
    out = _run(window_days=7)
    # day > since: the seven days that end today.
    assert ch.statements(RANKING)[0].params["since"] == date(2026, 3, 3)
    assert ch.statements(SERVED_SUM)[0].params["since"] == date(2026, 3, 3)
    # The receipts cover the same days: from the first second of the day after `since`.
    assert ch.statements(RUNS)[0].params["since"] == datetime(2026, 3, 4)
    assert ch.statements(USAGE)[0].params["ids"] == [_id(1), _id(2)]
    assert [(i.used_count, i.harm_count) for i in out.items] == [(4, 1), (0, 0)]
    assert out.window_days == 7


@pytest.mark.parametrize("failing", [RANKING, USAGE])
def test_a_failed_statement_fails_the_call(
    monkeypatch: pytest.MonkeyPatch, failing: str, disputed: _DisputeRead
) -> None:
    """Fails when a failed ranking or usage read is answered."""

    def boom(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError(f"statement failed: {failing}")

    ch = RecordingCH()
    routes = ((RANKING, [_row("conflict", 1)]), (USAGE, []), (SERVED_SUM, [{"served": 0}]))
    for needle, rows in routes:
        ch.on(needle, boom if needle == failing else rows)
    ch.install(monkeypatch)
    with pytest.raises(RuntimeError, match="statement failed"):
        _run()
    # The call failed before the run read and before any lister read.
    assert ch.statements(RUNS) == []
    assert disputed.sequential == []


@pytest.mark.parametrize("served", [0, 3])
def test_a_failed_served_sum_answers_no_total(
    monkeypatch: pytest.MonkeyPatch, served: int, disputed: _DisputeRead
) -> None:
    """The served total is read apart from the ranking. When that read fails the call
    answers with no total, `degraded` names it, and `served_recorded` is true, since
    whether a read is recorded is not known, while each item keeps the count the ranking
    read: never a total of 0 or `served_recorded` false, which read as no read recorded of
    any row. Fails when the failure fails the call or claims no read."""

    def boom(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError("statement failed")

    ch = RecordingCH()
    ch.on(RANKING, [_row("conflict", 1, served=served)])
    ch.on(USAGE, [])
    ch.on(RUNS, [])
    ch.on(SERVED_SUM, boom)
    ch.install(monkeypatch)
    with degradations.scoped():
        out = _run()
        noted = degradations.current()
    assert (out.served_total, out.served_recorded) == (None, True)
    assert [i.served_count for i in out.items] == [served]
    assert [n.split(" (")[0] for n in noted] == ["namespace.worklist: served_total_unread"]


@pytest.mark.parametrize(
    ("shadows", "shape"),
    [({}, ""), ({"n~derived": (7,)}, worklist_app.MATCHED_TOTAL_SHAPE)],
    ids=["plain", "labelled"],
)
def test_a_served_total_matched_to_the_readable_rows_is_priced_as_its_shape(
    monkeypatch: pytest.MonkeyPatch, shadows: dict[str, tuple[int, ...]], shape: str
) -> None:
    """A call whose label scope is not plain sums the served rows matched to the rows the
    caller may read, a read of `loom.memory` the plain scope's ledger sum does not make, and
    is priced as the costlier shape that names it; a plain scope's call keeps the op's own
    budget. The shape is noted in the request's own context, where the transport reads it.
    Fails when the shape is noted inside a task, or for a plain scope's call."""
    from server.core import label_scope
    from server.observability.budget_shape import current_budget_shape

    ch = RecordingCH()
    ch.on(RANKING, [_row("conflict", 1, served=1)])
    ch.on(USAGE, [])
    ch.on(RUNS, [])
    ch.on(SERVED_SUM, [{"served": 3}])
    ch.install(monkeypatch)

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", loader)

    async def call() -> tuple[NamespaceWorklistOutput, str]:
        out = await namespace_worklist.handle_namespace_worklist(
            NamespaceWorklistInput(org="o", namespace="n")
        )
        return out, current_budget_shape()

    out, noted = asyncio.run(call())
    assert (out.served_total, noted) == (3, shape)
    priced = OP_SHAPE_BUDGETS_P99_MS["namespace.worklist"][worklist_app.MATCHED_TOTAL_SHAPE]
    assert priced > OP_BUDGETS_P99_MS["namespace.worklist"]


def test_a_row_the_authority_no_longer_serves_is_dropped_and_stays_in_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    ranked = [
        _row("conflict", 1, total=3),
        _row("conflict", 2, total=3),
        _row("proposal", 3, total=1),
    ]

    def ranking(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append(f"ranked lim={params['lim']}")
        return ranked

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        order.append(f"heads {len(keys)}")
        # k1 moved on to a newer version, k3 was deleted; k2 is at the version read.
        return {
            ("o", "n", "bot", "-", "-", "k1"): {"version": 8, "redacted_at": None},
            ("o", "n", "bot", "-", "-", "k2"): {"version": 7, "redacted_at": None},
        }

    async def admit(org: str, namespaces: Any, **_: object) -> bool:
        return False

    monkeypatch.setattr(lifecycle.pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle.pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(pg_validation, "admit", admit)
    ch = RecordingCH().on(RANKING, ranking).on(USAGE, []).on(SERVED_SUM, [{"served": 0}])
    ch.on(RUNS, []).install(monkeypatch)
    out = _run(limit=2)
    # The head check reads the rows the limit kept, after the statement.
    assert order == ["ranked lim=2", "heads 3"]
    assert [(i.kind, i.memory_id) for i in out.items] == [("conflict", _id(2))]
    by_kind = {k.kind: k for k in out.kinds}
    assert (by_kind["conflict"].total, by_kind["conflict"].truncated) == (3, True)
    assert (by_kind["proposal"].total, by_kind["proposal"].truncated) == (1, False)
    # The usage read names only what is still listed.
    assert ch.statements(USAGE)[0].params["ids"] == [_id(2)]


def test_a_shadow_row_is_checked_and_counted_under_the_namespace_it_is_stored_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row of the derived shadow keeps the namespace it is stored in: the Postgres
    authority's head check looks it up there, so it stays listed, and the reply names the
    target. Its `used` and `harm` are the credits recorded under the shadow alone: one
    recorded under the target is a target row's of its id. Fails when the ranking answer
    names each row's namespace as the target, which drops the row."""
    shadow = _row("proposal", 4, namespace="n~derived")

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        assert keys == [
            ("o", "n", "bot", "-", "-", "k1"),
            ("o", "n~derived", "bot", "-", "-", "k4"),
        ]
        return {k: {"version": 7, "redacted_at": None} for k in keys}

    async def admit(org: str, namespaces: Any, **_: object) -> bool:
        return False

    monkeypatch.setattr(lifecycle.pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle.pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(pg_validation, "admit", admit)
    usage = [
        {"namespace": "n~derived", "mid": _id(4), "used": 2, "harm": 0},
        {"namespace": "n", "mid": _id(4), "used": 0, "harm": 1},
    ]
    ch = _ch([_row("conflict", 1), shadow], usage=usage).install(monkeypatch)
    out = _run()
    assert [(i.kind, i.memory_id, i.used_count, i.harm_count) for i in out.items] == [
        ("conflict", _id(1), 0, 0),
        ("proposal", _id(4), 2, 0),
    ]
    assert out.namespace == "n"
    [read] = ch.statements(USAGE)
    assert (read.params["nss"], read.params["ids"]) == (["n", "n~derived"], [_id(1), _id(4)])


def test_a_kept_versions_credit_counts_on_its_own_row_and_not_the_shared_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's kept version keeps the shared row's id in the derived shadow, and the
    worklist can list both. Each counts the credits recorded under the name it is stored
    in, and the kept version none recorded under the target's. Fails when the totals are
    matched to a row by its id alone: one row would show the other's use and harm."""
    kept = _row("proposal", 1, namespace="n~derived")
    usage = [
        {"namespace": "n", "mid": _id(1), "used": 5, "harm": 0},
        {"namespace": "n~derived", "mid": _id(1), "used": 3, "harm": 2},
    ]
    _ch([_row("conflict", 1), kept], usage=usage).install(monkeypatch)
    out = _run()
    assert [(i.kind, i.memory_id, i.used_count, i.harm_count) for i in out.items] == [
        ("conflict", _id(1), 5, 0),
        ("proposal", _id(1), 3, 2),
    ]


def test_under_postgres_a_kept_version_takes_its_own_heads_kind_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, a shared hypothesis in `n` and a person's kept version
    of it in the shadow, with one identity and id: the kind state is read from the heads by
    their whole identity under the name each is stored in, with no requested version, so
    the shared row's item is refuted and the kept version's supported. Fails when the
    heads are read by key in the target alone and matched by id, which serves the kept
    version the shared row's state."""
    refuted = ["kind-status:refuted", "kind-status-by:writer"]
    supported = ["kind-status:supported", "kind-status-by:writer"]
    heads = {
        ("o", "n", "bot", "-", "-", "k4"): refuted,
        ("o", "n~derived", "bot", "-", "-", "k4"): supported,
    }
    asked: list[tuple[list[Any], bool]] = []

    def head(key: Any, tags: list[str]) -> dict[str, Any]:
        org, ns, agent, user_id, session_id, memory_key = key
        return {
            "org": org,
            "namespace": ns,
            "agent": agent,
            "user_id": user_id,
            "session_id": session_id,
            "memory_key": memory_key,
            "memory_id": _id(4),
            "memory_type": "hypothesis",
            "tags": tags,
            "status": "proposed",
            "label_set_id": 7 if ns == "n~derived" else 0,
            "input_namespaces": ["r1#0"] if ns == "n~derived" else [],
            "reach_removed": [],
        }

    async def by_identity(
        org: str, keys: list[Any], columns: tuple[str, ...], *, requested: bool = False
    ) -> dict[Any, dict[str, Any]]:
        asked.append((sorted(keys), requested))
        return {k: {c: head(k, heads[k])[c] for c in columns} for k in keys if k in heads}

    async def in_namespace(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        return [
            {**head(k, tags), "actor": "", "created_at": AT, "version": 7, "value": "v"}
            for k, tags in heads.items()
            if k[1] == namespace and k[5] in keys
        ]

    async def versions(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        return {k: {"version": 7, "redacted_at": None} for k in keys}

    async def admit(org: str, namespaces: Any, **_: object) -> bool:
        return False

    monkeypatch.setattr(lifecycle.pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle.pg_memory, "heads_by_keys", versions)
    monkeypatch.setattr(lifecycle.pg_memory, "guidance_heads_in", by_identity)
    monkeypatch.setattr(lifecycle.pg_memory, "live_key_heads", in_namespace)
    monkeypatch.setattr(pg_validation, "admit", admit)
    shadow = _row("proposal", 4, namespace="n~derived", memory_type="hypothesis")
    _ch([_row("proposal", 4, memory_type="hypothesis"), shadow]).install(monkeypatch)
    out = _run(kinds=["proposal"])
    states = [(i.memory_key, i.kind_state and i.kind_state.status) for i in out.items]
    assert sorted(states, key=str) == [("k4", "refuted"), ("k4", "supported")]
    assert asked == [(sorted(heads), False)]


def test_every_statement_runs_inside_the_published_barrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted: list[tuple[str, list[str]]] = []
    inside: list[bool] = []

    async def admit(org: str, namespaces: Any, **_: object) -> bool:
        admitted.append((org, list(namespaces)))
        return False

    def read(rows: list[dict[str, Any]]) -> Any:
        def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            inside.append(pg_validation._published.get() is not None)
            return rows

        return answer

    monkeypatch.setattr(pg_validation, "admit", admit)
    ch = RecordingCH()
    ch.on(RANKING, read([_row("conflict", 1)])).on(USAGE, read([]))
    ch.on(SERVED_SUM, read([{"served": 0}])).on(RUNS, read([]))
    ch.install(monkeypatch)
    _run()
    assert admitted == [("o", ["n"])]
    assert inside == [True, True, True, True]
    assert pg_validation._published.get() is None


def test_every_lister_runs_inside_the_read_barrier(monkeypatch: pytest.MonkeyPatch) -> None:
    admitted: list[tuple[str, list[str]]] = []

    async def admit(org: str, namespaces: Any, **_: object) -> bool:
        admitted.append((org, list(namespaces)))
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    listers = _table(
        monkeypatch,
        _kind("report"),
        _kind("review"),
        report=_Lister("report"),
        review=_Lister("review", error=RuntimeError("away")),
    )
    _ch([_row("conflict", 1)]).install(monkeypatch)
    _run(kinds=["report"])
    # One barrier for the call; a listed kind, a counted kind and a failing one read in it.
    assert admitted == [("o", ["n"])]
    assert (listers["report"].inside, listers["review"].inside) == ([True], [True])
    assert pg_validation._published.get() is None


def test_the_barriers_refusal_fails_the_call_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def behind(org: str, namespaces: Any, **_: object) -> bool:
        raise ProjectionBehindError("the projection is behind")

    monkeypatch.setattr(pg_validation, "admit", behind)
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    with pytest.raises(ProjectionBehindError):
        _run()
    assert ch.calls == []


def test_computed_at_is_read_once_the_barrier_let_the_reads_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [datetime(2026, 3, 10, 23, 59, 59)]

    async def admit(org: str, namespaces: Any, **_: object) -> bool:
        # The wait for the projection crosses 00:00 UTC.
        now[0] = datetime(2026, 3, 11, 0, 0, 1)
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    monkeypatch.setattr(namespace_worklist, "naive_utc_now_seconds", lambda: now[0])
    monkeypatch.setattr(worklist_app, "naive_utc_now", lambda: now[0])
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    out = _run(window_days=7)
    assert out.computed_at == datetime(2026, 3, 11, 0, 0, 1)
    # The window counts back from the day of `computed_at`.
    since = ch.statements(RANKING)[0].params["since"]
    assert since == out.computed_at.date() - timedelta(days=7)


def test_window_and_limit_bounds() -> None:
    for bad in ({"window_days": 0}, {"window_days": 91}, {"limit": 0}, {"limit": 101}):
        with pytest.raises(ValidationError):
            NamespaceWorklistInput(org="o", namespace="n", **bad)
    for good in ({"window_days": 1}, {"window_days": 90}, {"limit": 1}, {"limit": 100}):
        NamespaceWorklistInput(org="o", namespace="n", **good)
    default = NamespaceWorklistInput(org="o", namespace="n")
    assert (default.window_days, default.limit, default.kinds) == (30, 10, None)
    # At most 64 names of at most 64 characters, so an echoed unknown name stays small and
    # a call may name every kind the table holds.
    assert len(KINDS) <= 64
    for bad in (["k"] * 65, ["k" * 65]):
        with pytest.raises(ValidationError):
            NamespaceWorklistInput(org="o", namespace="n", kinds=bad)
    NamespaceWorklistInput(org="o", namespace="n", kinds=["k"] * 21)
    NamespaceWorklistInput(org="o", namespace="n", kinds=["k" * 64] * 64)


def test_the_wire_text_names_no_op() -> None:
    """A field comment is a reference row and a docstring a tool or schema description:
    an op named there is renamed or marked by no listing. Op names travel as values."""
    handler_doc = namespace_worklist.handle_namespace_worklist.__doc__ or ""
    texts = {
        "models": inspect.getsource(models_worklist),
        "handler docstring": handler_doc,
    }
    for where, text in texts.items():
        named = sorted({m for m in re.findall(mcp_op.OP_MENTION, text) if m in OPERATIONS_BY_NAME})
        assert not named, f"{where} names {named}"
    # The built-in chat shows the handler docstring as the tool's text: one sentence.
    assert handler_doc.strip() == (
        "List what waits for a person's decision in one namespace, by kind."
    )
    assert (NamespaceWorklistInput.__doc__ or "").startswith(handler_doc.strip())


def test_the_call_is_read_only_and_listed_on_no_default_roster() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.toolsets import listed_under_all

    op = OPERATIONS_BY_NAME["namespace.worklist"]
    assert op.read_only and op.maturity == "experimental"
    assert not listed_under_all(op)
    # A token narrowed below the namespace is refused: the served counts have no user
    # or session to narrow by.
    assert not honours_read_scope("namespace.worklist")


RUN_FIELDS = ("runs", "runs_examined", "runs_readable", "grades", "runs_sampled")
NO_GRADE = {"pass": 0, "fail": 0, "ungraded": 0}


def _run_row(
    key: str, runs: int, examined: int, readable: int, passed: int, failed: int
) -> dict[str, Any]:
    """One row of the run read, as ClickHouse answers it."""
    return {
        "memory_key": key,
        "runs": runs,
        "runs_examined": examined,
        "runs_readable": readable,
        "passed": passed,
        "failed": failed,
    }


def _run_fields(item: WorklistItem) -> tuple[Any, ...]:
    return tuple(getattr(item, name) for name in RUN_FIELDS)


def _stewards(row: Any) -> tuple[str | None, str | None, str | None]:
    return row.steward, row.responsible, row.steward_problem


def test_run_numbers_are_null_when_receipts_are_not_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails on a zero, a `false`, or a receipt statement sent with the switch off."""
    from server.settings import settings

    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    runs = [_run_row("k1", 3, 3, 3, 1, 1)]
    ch = _ch([_row("conflict", 1, served=2)], runs=runs).install(monkeypatch)
    out = _run()
    assert out.runs_evidence == "not_recorded"
    assert _run_fields(out.items[0]) == (None, None, None, None, None)
    assert ch.statements(RUNS) == []
    # The served numbers come from the served rows, which the switch does not stop.
    assert (out.items[0].served_count, out.served_total) == (2, 2)
    # A call that lists no item answers from the switch too.
    _ch([]).install(monkeypatch)
    assert _run().runs_evidence == "not_recorded"


def test_run_numbers_are_null_and_the_call_answers_when_the_receipt_read_fails(
    monkeypatch: pytest.MonkeyPatch,
    under_stewardship: list[StewardshipItem],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when the call fails, `runs_evidence` is not `unavailable`, or any other
    field is missing."""
    # An admin lists every kind of the table.
    _as(monkeypatch, "admin")

    def boom(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError("the receipts are away: detail-of-the-failure")

    under_stewardship.append(_steward_item("k1", "overdue", agent="bot"))
    usage = [{"namespace": "n", "mid": _id(1), "used": 4, "harm": 1}]
    ranked = [_row("conflict", 1, served=2, total=3)]
    _ch(ranked, usage=usage, served=9, runs=boom).install(monkeypatch)
    with caplog.at_level(logging.WARNING), degradations.scoped():
        out = _run()
        noted = degradations.current()
    assert out.runs_evidence == "unavailable"
    item = out.items[0]
    assert _run_fields(item) == (None, None, None, None, None)
    assert (item.served_count, item.served_agents, item.last_served_at) == (2, 1, AT)
    assert (item.used_count, item.harm_count) == (4, 1)
    assert _stewards(item) == ("ana@example.com", "ana@example.com", "")
    assert (out.served_total, out.served_recorded, out.graded_covers) == (9, True, GRADED_COVERS)
    assert [k.kind for k in out.kinds] == [k.kind for k in KINDS]
    assert ([e.kind for e in out.entries], out.not_listed) == (["review"], [])
    assert noted == ["namespace.worklist: runs_unavailable"]
    # The log names the error's class and nothing of its text.
    said = [r.getMessage() for r in caplog.records if "run evidence" in r.getMessage()]
    assert said == ["worklist run evidence could not be read: RuntimeError"]


def test_a_read_outside_any_run_is_not_a_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the statement lacks the no-run parameter, the session form or the
    `SERVED` fragment, or writes any of them as a literal."""
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    _run()
    sent = ch.statements(RUNS)[0]
    sql = " ".join(sent.sql.split())
    assert "run_id != {no_run:String}" in sql
    assert "NOT match(run_id, {session_form:String})" in sql
    assert receipt_reads.SERVED in sql
    assert (sent.params["no_run"], sent.params["session_form"]) == (SENTINEL, SESSION_RUN_ID_SQL)
    assert sent.params["inspectors"] == list(INSPECTOR_CONSUMERS)
    for literal in (f"'{SENTINEL}'", "mcp-", *INSPECTOR_CONSUMERS):
        assert literal not in sent.sql, literal
    # Both tables are read in the request's namespace alone.
    assert sql.count("org = {org:String} AND namespace = {ns:String}") == 2
    assert (sent.params["org"], sent.params["ns"], sent.params["kind"]) == ("o", "n", "memory")


def test_grades_sum_to_the_readable_runs_and_never_move_used_or_harm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the three grades do not sum to `runs_readable`, when the map holds
    another key, or when a grade changes a served, used or harm number."""
    usage = [{"namespace": "n", "mid": _id(1), "used": 4, "harm": 1}]
    ranked = [_row("conflict", 1, served=6)]
    _ch(ranked, usage=usage).install(monkeypatch)
    before = _run().items[0]
    _ch(ranked, usage=usage, runs=[_run_row("k1", 7, 7, 6, 2, 3)]).install(monkeypatch)
    item = _run().items[0]
    assert item.grades == {"pass": 2, "fail": 3, "ungraded": 1}
    assert sum(item.grades.values()) == item.runs_readable == 6
    assert (item.runs, item.runs_examined, item.runs_sampled) == (7, 7, False)
    for name in ("served_count", "served_agents", "last_served_at", "used_count", "harm_count"):
        assert getattr(item, name) == getattr(before, name), name
    for readable, passed, failed in [(0, 0, 0), (5, 5, 0), (5, 0, 5), (9, 4, 2)]:
        grades = run_numbers(_run_row("k", readable, readable, readable, passed, failed))["grades"]
        assert list(grades) == ["pass", "fail", "ungraded"]
        assert sum(grades.values()) == readable


def test_a_run_stored_in_another_namespace_is_examined_and_not_readable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a run with no run row in the namespace is readable or takes a grade,
    `ungraded` included."""
    _ch([_row("conflict", 1)], runs=[_run_row("k1", 3, 3, 2, 1, 1)]).install(monkeypatch)
    item = _run().items[0]
    assert (item.runs, item.runs_examined, item.runs_readable) == (3, 3, 2)
    assert item.grades == {"pass": 1, "fail": 1, "ungraded": 0}
    # Neither readable run graded: the third run is not a third ungraded one.
    assert run_numbers(_run_row("k", 3, 3, 2, 0, 0))["grades"] == NO_GRADE | {"ungraded": 2}


def test_runs_is_exact_and_runs_sampled_is_set_past_fifty_runs_of_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `runs` is cut to the examined runs, when `runs_sampled` is set at the
    bound, or when the statement counts a key's runs after the cut."""
    rows = [_run_row("k1", 51, 50, 50, 20, 10), _run_row("k2", 50, 50, 50, 50, 0)]
    ch = _ch([_row("conflict", 1), _row("conflict", 2)], runs=rows).install(monkeypatch)
    first, second = _run().items
    assert (first.runs, first.runs_examined, first.runs_sampled) == (51, 50, True)
    assert (second.runs, second.runs_examined, second.runs_sampled) == (50, 50, False)
    sent = ch.statements(RUNS)[0]
    assert sent.params["examined"] == RUNS_EXAMINED == 50
    sql = " ".join(sent.sql.split())
    counted = sql.index("count() OVER (PARTITION BY item_key) AS runs")
    assert counted < sql.index("LIMIT {examined:UInt32} BY item_key")


def test_a_key_with_no_run_answers_zeros_when_receipts_are_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a key the read answered no row for keeps null run numbers."""
    ranked = [_row("conflict", 1, served=4), _row("conflict", 2)]
    _ch(ranked, runs=[_run_row("k2", 1, 1, 1, 1, 0)]).install(monkeypatch)
    out = _run()
    assert out.runs_evidence == "recorded"
    assert _run_fields(out.items[0]) == (0, 0, 0, NO_GRADE, False)
    assert _run_fields(out.items[1]) == (1, 1, 1, NO_GRADE | {"pass": 1}, False)


def test_the_run_read_names_only_the_listed_keys_and_is_skipped_with_no_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read names a key of a kind that was not listed, names a key twice,
    runs twice, or runs for a call that lists no memory row."""
    ranked = [
        _row("conflict", 1, total=2),
        # A user's copy of the same key.
        _row("conflict", 2, memory_key="k1", user_id="u1"),
        _row("proposal", 3),
    ]
    ch = _ch(ranked, runs=[_run_row("k1", 2, 2, 2, 1, 1)]).install(monkeypatch)
    out = _run(kinds=["conflict"])
    assert [s.params["keys"] for s in ch.statements(RUNS)] == [["k1"]]
    # The copies of a key share its numbers.
    assert [_run_fields(i) for i in out.items] == [
        (2, 2, 2, {"pass": 1, "fail": 1, "ungraded": 0}, False)
    ] * 2
    ch = _ch(ranked).install(monkeypatch)
    out = _run(kinds=[])
    assert (ch.statements(RUNS), out.items, out.runs_evidence) == ([], [], "recorded")


def test_the_run_read_runs_under_its_own_time_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the run read is left to the read deadline, which is longer than the
    call's budget, or when its bound stays on the statements after it."""
    seen: list[float] = []

    def runs(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        seen.append(statement_timeout_var.get())
        return [_run_row("k1", 1, 1, 1, 1, 0)]

    _ch([_row("conflict", 1)], runs=runs).install(monkeypatch)

    async def call() -> tuple[NamespaceWorklistOutput, float]:
        out = await namespace_worklist.handle_namespace_worklist(
            NamespaceWorklistInput(org="o", namespace="n")
        )
        return out, statement_timeout_var.get()

    out, after = asyncio.run(call())
    assert seen == [receipt_reads.RUNS_MAX_SECONDS]
    # Inside the call's budget, so a slow read is `unavailable` before the call is late.
    assert 0 < receipt_reads.RUNS_MAX_SECONDS * 1000 < OP_BUDGETS_P99_MS["namespace.worklist"]
    assert (out.runs_evidence, out.items[0].runs, after) == ("recorded", 1, 0.0)


def test_stewards_are_null_when_the_stewardship_read_is_unavailable_and_empty_when_nobody_is_named(
    monkeypatch: pytest.MonkeyPatch, disputed: _DisputeRead
) -> None:
    """Fails when an unread steward reads as nobody, when a target with no assignment
    reads as unread, or when an entry stewardship does not address is null."""
    # An admin lists every kind of the table.
    _as(monkeypatch, "admin")
    disputed.disputes = [_dispute("refund")]
    # One open report on the document `doc/0`.
    monkeypatch.setitem(worklist_app.LISTERS, "report", _Lister("report", total=1))
    # A shared row, and a user's row.
    _ch([_row("conflict", 1), _row("conflict", 2, user_id="u1")]).install(monkeypatch)
    out = _run()
    # The read answered and names nobody.
    assert [_stewards(i) for i in out.items] == [("", "", ""), ("", "", "")]
    assert {e.kind: _stewards(e) for e in out.entries} == {
        "definition_dispute": ("", "", ""),
        "report": ("", "", ""),
    }
    assert (out.fallback_steward, out.fallback_problem) == ("", "")

    for failure in (OverloadedError("retry"), stewardship_app.Attention(too_large=True)):

        async def attention(
            org: str, namespace: str, now: datetime, failure: Any = failure
        ) -> stewardship_app.Attention:
            if isinstance(failure, Exception):
                raise failure
            return cast(stewardship_app.Attention, failure)

        monkeypatch.setattr(stewardship_app, "attention", attention)
        out = _run()
        assert [(n.kind, n.cause) for n in out.not_listed] == [("review", "unavailable")]
        # Stewardship never addresses a user's row: nothing about it was unread.
        assert [_stewards(i) for i in out.items] == [(None, None, None), ("", "", "")]
        assert {e.kind: _stewards(e) for e in out.entries} == {
            # A definition is no target of stewardship: nothing about it was unread.
            "definition_dispute": ("", "", ""),
            "report": (None, None, None),
        }
        assert (out.fallback_steward, out.fallback_problem) == (None, None)


def test_a_users_row_and_an_ended_stewardship_name_no_steward(
    monkeypatch: pytest.MonkeyPatch, under_stewardship: list[StewardshipItem]
) -> None:
    """Fails when a steward is named for a user's or a session's row, for a target whose
    stewardship was ended, for a row of another agent than the assignment's, or when a
    named steward's problem and the account that acts are not the derived item's."""
    under_stewardship.extend(
        [
            _steward_item(
                "k1",
                "current",
                agent="bot",
                steward="group:docs",
                responsible="lead@example.com",
                problem="group_inactive",
            ),
            # Ended: the assignment is stored, with no state.
            _steward_item("k2", None, agent="bot", review_every_days=0),
            _steward_item("k3", "overdue", agent="another"),
            _steward_item("k4", "current", agent="bot"),
            _steward_item("k5", "current", agent="bot"),
            _steward_item("k6", "current", agent="bot", responsible="", problem="steward_revoked"),
        ]
    )
    ranked = [
        _row("conflict", 1),
        _row("conflict", 2),
        _row("conflict", 3),
        _row("conflict", 4, user_id="u1"),
        _row("conflict", 5, session_id="s1"),
        _row("conflict", 6),
        _row("conflict", 7),
    ]
    _ch(ranked).install(monkeypatch)
    assert [_stewards(i) for i in _run().items] == [
        ("group:docs", "lead@example.com", "group_inactive"),
        ("", "", ""),
        ("", "", ""),
        ("", "", ""),
        ("", "", ""),
        ("ana@example.com", "", "steward_revoked"),
        ("", "", ""),
    ]


def test_the_stewardship_derivation_is_read_once_a_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the steward fill makes a second read: the read that lists the reviews
    names the steward of every item and entry and the fallback steward."""
    # An admin lists every kind of the table.
    _as(monkeypatch, "admin")
    reads: list[str] = []
    derived = stewardship_app.Attention(
        items=(
            _steward_item("k1", "overdue", agent="bot"),
            _steward_item("doc/0", "current", target_kind="document", agent="-"),
        ),
        fallback="lead@example.com",
        fallback_problem="steward_no_grant",
    )

    async def attention(org: str, namespace: str, now: datetime) -> stewardship_app.Attention:
        reads.append(namespace)
        return derived

    monkeypatch.setattr(stewardship_app, "attention", attention)

    class _AgentNamed(_Lister):
        """A lister whose entries name an agent: a document is one target whatever
        agent an entry carries."""

        async def __call__(
            self, org: str, namespace: str, limit: int, caller: Caller
        ) -> tuple[int, bool, list[Entry]]:
            total, capped, entries = await super().__call__(org, namespace, limit, caller)
            return total, capped, [dataclasses.replace(e, agent="bot") for e in entries]

    # One open report on the document `doc/0`.
    monkeypatch.setitem(worklist_app.LISTERS, "report", _AgentNamed("report", total=1))
    _ch([_row("conflict", 1)]).install(monkeypatch)
    out = _run()
    assert reads == ["n"]
    named = ("ana@example.com", "ana@example.com", "")
    assert [_stewards(i) for i in out.items] == [named]
    assert {(e.kind, e.target_kind): _stewards(e) for e in out.entries} == {
        ("report", "document"): named,
        ("review", "memory"): named,
    }
    assert (out.fallback_steward, out.fallback_problem) == ("lead@example.com", "steward_no_grant")
    # A call that counts the reviews without listing them reads once too.
    reads.clear()
    out = _run(kinds=["conflict"])
    assert (reads, [_stewards(i) for i in out.items]) == (["n"], [named])


@pytest.mark.parametrize("kind", ["report", LINK_SUGGESTION])
def test_a_report_or_a_suggestion_names_the_steward_of_its_key_under_any_agent(
    kind: str, monkeypatch: pytest.MonkeyPatch, under_stewardship: list[StewardshipItem]
) -> None:
    """A report and a suggestion name a memory by its key alone. Fails when such an entry
    names nobody for a key whose row has a steward under an agent, names one steward where
    the key's rows under two agents have different ones, or names anybody for a key nobody
    looks after."""
    _as(monkeypatch, "admin")
    under_stewardship.extend(
        [
            _steward_item("billing/plan", "current", agent="bot"),
            _steward_item("deploy/window", "current", agent="bot"),
            _steward_item(
                "deploy/window",
                "current",
                agent="docs",
                steward="group:ops",
                responsible="lead@example.com",
            ),
        ]
    )

    class _OnMemory(_Lister):
        """A lister whose entries name memories by key, with no agent, as a report and a
        suggestion do."""

        keys = ("billing/plan", "deploy/window", "unheld/key")

        async def __call__(
            self, org: str, namespace: str, limit: int, caller: Caller
        ) -> tuple[int, bool, list[Entry]]:
            total, capped, entries = await super().__call__(org, namespace, limit, caller)
            return (
                total,
                capped,
                [
                    dataclasses.replace(e, target_kind="memory", target_key=key)
                    for e, key in zip(entries, self.keys, strict=False)
                ],
            )

    monkeypatch.setitem(worklist_app.LISTERS, kind, _OnMemory(kind, total=3))
    _ch([]).install(monkeypatch)
    out = _run()
    assert {e.target_key: _stewards(e) for e in out.entries if e.kind == kind} == {
        "billing/plan": ("ana@example.com", "ana@example.com", ""),
        # Two rows of the key, two stewards: no one steward is the entry's.
        "deploy/window": (None, None, None),
        "unheld/key": ("", "", ""),
    }


def test_the_graded_sentence_names_the_examined_bound() -> None:
    """Fails when `GRADED_COVERS` and `RUNS_EXAMINED` disagree."""
    assert re.findall(r"[0-9]+", GRADED_COVERS) == [str(RUNS_EXAMINED)]
    assert GRADED_COVERS == (
        "A grade is its run's: a failed run that was served this key does not show the key "
        "caused the failure. Grades are read for the newest 50 runs of a key, and only for "
        "runs stored in this namespace."
    )


# ---------------------------------------------------------------- changed evidence


def _changed(out: NamespaceWorklistOutput) -> Any:
    return next(k for k in out.kinds if k.kind == EVIDENCE_CHANGED)


def _evidence_ids(statement: Any) -> list[str]:
    """Every id the ranking statement bound for the changed-evidence kind, in order."""
    names = sorted(
        (name for name in statement.params if name.startswith("evidence_rows_")),
        key=lambda name: int(name.rsplit("_", 1)[1]),
    )
    return [row[0] for name in names for row in statement.params[name]]


def test_the_kind_calls_the_curators_citing_function_and_defines_no_rule(
    monkeypatch: pytest.MonkeyPatch, citing: _CitingRead
) -> None:
    """Fails when the kind's ids come from anything but `stale_citing`, or when a
    worklist module names a document hash column or compares one."""
    # The function the worklist imports is the curator's, asked at the curator's cap.
    assert STALE_CITING is curator_citing.stale_citing
    citing.finds(3)
    citing.finds(1, curator_codes.SOURCE_GONE)
    ch = _ch([_row(EVIDENCE_CHANGED, 3, total=2), _row(EVIDENCE_CHANGED, 1, total=2)])
    ch.install(monkeypatch)
    out = _run()
    assert citing.asked == [("o", "n", curator_store.SCAN_CAP)]
    # The statement lists the ids the rule named and no other row under the kind.
    (ranking,) = ch.statements(RANKING)
    assert _evidence_ids(ranking) == [_id(3), _id(1)]
    assert "memory_key) IN {evidence_rows_0:Array(Tuple(UUID," in ranking.sql
    assert (_changed(out).total, _changed(out).capped) == (2, False)
    # No module of the worklist restates the rule: none names a hash, a document's head
    # or the function that compares the two.
    for module in (worklist_rules, worklist_app, worklist_store):
        source = inspect.getsource(module)
        for word in ("sha256", "citation_state", "head_states", "loom.documents"):
            assert word not in source, (module.__name__, word)


def test_a_failed_citing_read_makes_the_kind_unavailable_and_the_other_row_kinds_answer(
    monkeypatch: pytest.MonkeyPatch, citing: _CitingRead, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the call fails, when the kind has a row in `kinds`, or when a conflict
    seeded beside it is not listed."""
    citing.error = BackendUnavailableError("the document store is away")
    ch = _ch([_row("conflict", 1, total=4)]).install(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=worklist_app.log.name), degradations.scoped():
        out = _run(kinds=["conflict", EVIDENCE_CHANGED])
        noted = degradations.current()
    assert all(k.kind != EVIDENCE_CHANGED for k in out.kinds)
    assert [n.model_dump() for n in out.not_listed if n.kind == EVIDENCE_CHANGED] == [
        {
            "kind": EVIDENCE_CHANGED,
            "cause": "unavailable",
            "listing_role": "viewer",
            "code": "BACKEND_UNAVAILABLE",
        }
    ]
    assert [(i.kind, i.memory_id) for i in out.items] == [("conflict", _id(1))]
    by_kind = {k.kind: k.total for k in out.kinds}
    assert (by_kind["conflict"], by_kind["stale_verification"], by_kind["proposal"]) == (4, 0, 0)
    # The statement ran without the kind.
    (ranking,) = ch.statements(RANKING)
    assert _evidence_ids(ranking) == [] and EVIDENCE_CHANGED not in ranking.sql
    assert f"namespace.worklist: kind_unavailable ({EVIDENCE_CHANGED})" in noted
    # The log line holds the error's class and not its text.
    assert [r.getMessage() for r in caplog.records] == [
        f"worklist kind {EVIDENCE_CHANGED} could not be read: BackendUnavailableError"
    ]


def test_a_failed_ranking_statement_still_fails_the_call_after_the_citing_read(
    monkeypatch: pytest.MonkeyPatch, citing: _CitingRead
) -> None:
    """Fails when the guard on the citing read also answers a failed ranking statement."""
    citing.finds(1)

    def boom(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError("statement failed")

    RecordingCH().on(RANKING, boom).install(monkeypatch)
    with pytest.raises(RuntimeError, match="statement failed"):
        _run()
    assert len(citing.asked) == 1


def test_a_cut_citing_scan_marks_the_kind_capped(
    monkeypatch: pytest.MonkeyPatch, citing: _CitingRead
) -> None:
    """Fails when a scan that stopped at its cap answers a total that reads as whole, or
    when another row kind is marked capped with it."""
    citing.finds(1)
    citing.cut = True
    _ch([_row(EVIDENCE_CHANGED, 1), _row("conflict", 2)]).install(monkeypatch)
    out = _run()
    assert {k.kind: k.capped for k in out.kinds if k.kind in ROWS} == {
        "conflict": False,
        EVIDENCE_CHANGED: True,
        "stale_verification": False,
        "proposal": False,
    }
    assert _changed(out).total == 1
    # A whole scan is not capped.
    citing.cut = False
    assert _changed(_run()).capped is False


def test_the_evidence_ids_are_bound_in_parameters_that_each_fit_one_field() -> None:
    """Fails when any bound list is longer than one form field carries, or an id is
    bound twice or not at all."""
    ids = [str(uuid.UUID(int=n)) for n in range(1, curator_store.SCAN_CAP + 1)]
    ch = RecordingCH().on(RANKING, [])
    asyncio.run(worklist_store.ranked("o", "n", date(2026, 1, 1), 10, scope=WHOLE_NAMESPACE, ch=ch))
    asyncio.run(
        worklist_store.ranked(
            "o",
            "n",
            date(2026, 1, 1),
            10,
            scope=WHOLE_NAMESPACE,
            evidence_rows=[(i, "n", "bot", "-", "-", "k") for i in ids],
            ch=ch,
        )
    )
    without, bound = ch.statements(RANKING)
    assert _evidence_ids(without) == [] and "evidence_rows" not in without.sql
    names = [name for name in bound.params if name.startswith("evidence_rows_")]
    # The cap's ids do not fit one field: they travel in more than one list.
    assert len(names) > 1
    for name in names:
        assert len(format_bind_value(bound.params[name]).encode()) <= ch_params.FIELD_BYTES
        # Each list is a bound array of identities, named where a row is tagged with the kind
        # and where the rows are filtered.
        assert (
            bound.sql.count(
                f"memory_key) IN {{{name}:Array(Tuple(UUID, String, String, String, String, String))}}"
            )
            == 2
        )
    assert _evidence_ids(bound) == ids
    # No id is formatted into the statement.
    assert ids[0] not in bound.sql and ids[-1] not in bound.sql


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("memory_key", "k2"),
        ("agent", "other"),
        ("user_id", "other"),
        ("session_id", "other"),
        ("namespace", "shadow"),
    ],
)
def test_worklist_cites_the_right_holder_of_a_restored_id(
    monkeypatch: pytest.MonkeyPatch, citing: _CitingRead, field: str, value: str
) -> None:
    first = _row(EVIDENCE_CHANGED, 1, total=2)
    second = {**first, field: value}
    for row, code in [(first, curator_codes.SOURCE_CHANGED), (second, curator_codes.SOURCE_GONE)]:
        citing.findings.append(
            curator_citing.CitingFinding(
                row["id"],
                code,
                "document:kb://example",
                (row["agent"], row["user_id"], row["session_id"], row["memory_key"]),
                row["version"] if row is first else None,
                row["namespace"],
            )
        )
    ch = _ch([first, second]).install(monkeypatch)
    assert [item.state for item in _run().items] == ["source_changed", "source_gone"]
    (ranking,) = ch.statements(RANKING)
    bound = [
        row for name, part in ranking.params.items() if name.startswith("evidence_") for row in part
    ]
    assert any(value in row for row in bound)


def test_an_item_carries_its_citing_code_as_state_and_other_kinds_carry_none(
    monkeypatch: pytest.MonkeyPatch, citing: _CitingRead
) -> None:
    """Fails when a row that is conflicted and cites a changed document is not an item
    under each kind, or when the state is on an item of another kind."""
    citing.finds(1)
    citing.finds(2, curator_codes.SOURCE_GONE)
    ranked = [
        _row("conflict", 1, total=1, served=3),
        _row(EVIDENCE_CHANGED, 1, total=2, served=3),
        _row(EVIDENCE_CHANGED, 2, total=2),
        _row("proposal", 4, total=1),
    ]
    _ch(ranked).install(monkeypatch)
    out = _run()
    assert [(i.kind, i.memory_id, i.state) for i in out.items] == [
        ("conflict", _id(1), ""),
        (EVIDENCE_CHANGED, _id(1), "source_changed"),
        (EVIDENCE_CHANGED, _id(2), "source_gone"),
        ("proposal", _id(4), ""),
    ]
    # The item is a memory row's, with every field one carries, and names no document.
    changed = out.items[1].model_dump()
    conflict = out.items[0].model_dump()
    assert set(changed) == set(conflict)
    assert {k: v for k, v in changed.items() if k not in ("kind", "state")} == {
        k: v for k, v in conflict.items() if k not in ("kind", "state")
    }
    assert "kb://" not in out.model_dump_json()
    kind = _changed(out)
    assert (kind.total, kind.settle_op, kind.settle_role, kind.listing_role) == (
        2,
        "memory.update_by_id",
        "writer",
        "viewer",
    )
    assert kind.reason == (
        "The fact cites a document whose title or text has changed since it was cited, or "
        "that was deleted. Read the document and save the fact's text, changed or not: the "
        "save stands behind the text as it is now."
    )


def test_no_citing_fact_leaves_the_kind_out_of_the_statement_with_a_total_of_zero(
    monkeypatch: pytest.MonkeyPatch, citing: _CitingRead
) -> None:
    """Fails when a namespace with no stale citing fact binds an empty list, or when the
    kind is missing from the answer. The citing read runs whatever `kinds` names."""
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    for asked in (None, ["conflict"], [], [EVIDENCE_CHANGED]):
        out = _run(kinds=asked)
        assert (_changed(out).total, _changed(out).capped, _changed(out).truncated) == (
            0,
            False,
            False,
        )
        assert all(i.kind != EVIDENCE_CHANGED for i in out.items)
    assert len(citing.asked) == 4
    for ranking in ch.statements(RANKING):
        assert EVIDENCE_CHANGED not in ranking.sql
        assert not [name for name in ranking.params if name.startswith("evidence_rows")]


def test_the_citing_read_runs_inside_the_read_barrier_before_the_ranking_statement(
    monkeypatch: pytest.MonkeyPatch, citing: _CitingRead
) -> None:
    """Fails when the citing read is answered from a projection behind the authority, or
    runs after the statement that needs its ids."""
    order: list[str] = []

    async def admit(org: str, namespaces: Any, **_: object) -> bool:
        return False

    def ranking(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append(f"ranking after {len(citing.asked)} citing read")
        return []

    monkeypatch.setattr(pg_validation, "admit", admit)
    ch = RecordingCH().on(RANKING, ranking).on(SERVED_SUM, [{"served": 0}])
    ch.install(monkeypatch)
    _run()
    assert citing.inside == [True]
    assert order == ["ranking after 1 citing read"]


# ---------------------------------------------------------------- the curator's drafts


def _draft_kind(out: NamespaceWorklistOutput) -> Any:
    return next(k for k in out.kinds if k.kind == "curator_draft")


def _where(sql: str) -> str:
    """A statement's filter over the queue, with its whitespace folded."""
    after = " ".join(sql.split()).split("FROM loom.learnings_queue FINAL WHERE ", 1)[1]
    return re.split(r" (?:ORDER BY|LIMIT) ", after, maxsplit=1)[0]


def _draft_statements(source_kind: str = CURATOR_DRAFT_KIND) -> tuple[Any, Any]:
    """The count and the list of the open drafts of `source_kind` as the store issues
    them, read sequentially."""
    ch = RecordingCH().on("count() AS n", [{"n": 0}]).on(DRAFTS, [])
    sequential: list[bool] = []

    class _Reads(RecordingCH):
        def _read(self, *args: Any, **kwargs: Any) -> Any:
            sequential.append(sequential_reads_var.get())
            return ch._read(*args, **kwargs)

    reads = _Reads()
    asyncio.run(DRAFT_COUNT("o", "n", source_kind, limit=1001, ch=reads))
    asyncio.run(DRAFT_ROWS("o", "n", source_kind, limit=10, ch=reads))
    # Both read what every landed write left: a draft just written or decided is seen.
    assert sequential == [True, True]
    count, rows = ch.calls
    return count, rows


def test_the_draft_rows_statement_selects_no_text() -> None:
    """Fails when the statement's select list names the proposed value, the rationale,
    the evidence, the supporters or the decision reason."""
    _, rows = _draft_statements()
    sql = " ".join(rows.sql.split())
    select = sql.split(" FROM loom.learnings_queue", 1)[0]
    assert select == (
        "SELECT toString(candidate_id) AS candidate_id, memory_key, agent, proposed_at"
    )
    for column in (
        "proposed_value",
        "rationale",
        "evidence",
        "supporters",
        "decision_reason",
        "source_resource_id",
    ):
        assert column not in select
    # The oldest proposed first, under the call's limit, of the one kind.
    assert sql.endswith("ORDER BY proposed_at ASC, candidate_id ASC LIMIT {lim:UInt32}")
    assert rows.params == {"org": "o", "ns": "n", "kind": CURATOR_DRAFT_KIND, "lim": 10}


def test_the_draft_list_and_the_count_share_one_predicate() -> None:
    """Fails when the two statements' `WHERE` clauses differ: the total and the list
    would disagree on a decided draft or on one an erasure blanked."""
    count, rows = _draft_statements()
    assert _where(count.sql) == _where(rows.sql)
    assert _where(rows.sql) == (
        "org = {org:String} AND namespace = {ns:String} AND source_kind = {kind:String} "
        "AND status = 'pending' AND proposed_value != ''"
    )
    assert count.params == {"org": "o", "ns": "n", "kind": CURATOR_DRAFT_KIND, "lim": 1001}


def test_the_proposed_operation_reads_share_the_open_draft_predicate() -> None:
    """Fails when the count and the list of the proposed live operations filter apart,
    read another kind, read a replica behind the last decision, or the list leaves out
    the value its entry is named from."""
    count, rows = _draft_statements(LIVE_OPERATION_DRAFT_KIND)
    assert _where(count.sql) == _where(rows.sql) == _where(_draft_statements()[1].sql)
    sql = " ".join(rows.sql.split())
    assert sql.split(" FROM loom.learnings_queue", 1)[0] == (
        "SELECT toString(candidate_id) AS candidate_id, proposed_value, proposed_at"
    )
    assert sql.endswith("ORDER BY proposed_at ASC, candidate_id ASC LIMIT {lim:UInt32}")
    assert count.params == {"org": "o", "ns": "n", "kind": LIVE_OPERATION_DRAFT_KIND, "lim": 1001}
    assert rows.params == {"org": "o", "ns": "n", "kind": LIVE_OPERATION_DRAFT_KIND, "lim": 10}


def test_the_draft_count_past_its_cap_marks_the_kind_capped(
    monkeypatch: pytest.MonkeyPatch, drafts: _DraftReads
) -> None:
    """Fails when 1,001 counted drafts answer a total that reads as whole."""
    _as(monkeypatch, "admin")
    assert worklist_app.CANDIDATE_COUNT_CAP == 1000
    drafts.rows = [_draft(n) for n in range(1001)]
    _ch([]).install(monkeypatch)
    out = _run(limit=5)
    kind = _draft_kind(out)
    assert (kind.total, kind.capped, kind.truncated) == (1000, True, True)
    # The count stops one past the cap, and the list reads the call's limit.
    assert (drafts.counts, drafts.lists) == ([1001], [5])
    # At the cap the total is exact.
    drafts.rows = drafts.rows[:1000]
    kind = _draft_kind(_run(kinds=[]))
    assert (kind.total, kind.capped) == (1000, False)
    # Counted only: no row is read.
    assert drafts.lists == [5]


def test_a_curator_draft_entry_names_the_candidate_and_key_and_no_text(
    monkeypatch: pytest.MonkeyPatch, drafts: _DraftReads
) -> None:
    """Fails when an entry carries a word of the draft, its question, its rationale or
    its evidence, or does not name what the review takes."""
    _as(monkeypatch, "admin")
    drafts.rows = [_draft(1), _draft(2, agent="")]
    _ch([]).install(monkeypatch)
    out = _run()
    unnamed = {"steward": "", "responsible": "", "steward_problem": ""}
    assert [e.model_dump() for e in out.entries] == [
        {
            "kind": "curator_draft",
            "target_kind": "memory",
            "target_key": "curator/gap/question-1",
            "agent": "curator",
            "ref": _id(1),
            "revision": None,
            "state": "pending",
            "label": "curator/gap/question-1",
            "waiting_since": AT + timedelta(seconds=1),
            **unnamed,
        },
        {
            "kind": "curator_draft",
            "target_kind": "memory",
            "target_key": "curator/gap/question-2",
            # A candidate stored with no agent names none.
            "agent": "-",
            "ref": _id(2),
            "revision": None,
            "state": "pending",
            "label": "curator/gap/question-2",
            "waiting_since": AT + timedelta(seconds=2),
            **unnamed,
        },
    ]
    served = out.model_dump_json()
    for word in ("Drafted answer text", "Drafted rationale", "Drafted evidence", "gap-of-question"):
        assert word not in served
    kind = _draft_kind(out)
    assert (kind.total, kind.capped, kind.listing_role) == (2, False, "admin")
    assert (kind.settle_op, kind.settle_role) == ("learnings.review", "admin")
    assert kind.reason == (
        "The curator drafted an answer to a repeated question or to a missing-knowledge "
        "report from a shared document. It is a candidate, not a fact, and no reader is "
        "served it until an admin accepts or rejects it."
    )


def test_a_caller_below_admin_never_reaches_the_draft_lister(
    monkeypatch: pytest.MonkeyPatch, drafts: _DraftReads
) -> None:
    """Fails when either draft statement runs for a writer or a viewer, or when one of
    them learns a candidate, a key or a count."""
    drafts.rows = [_draft(1)]
    _ch([]).install(monkeypatch)
    for role in ("writer", "viewer"):
        _as(monkeypatch, role)
        for asked in (None, ["curator_draft"], []):
            out = _run(kinds=asked)
            assert all(k.kind != "curator_draft" for k in out.kinds)
            assert [n.model_dump() for n in out.not_listed if n.kind == "curator_draft"] == [
                {"kind": "curator_draft", "cause": "role", "listing_role": "admin", "code": ""}
            ]
            assert all(e.kind != "curator_draft" for e in out.entries)
            assert "curator/gap" not in out.model_dump_json()
    assert (drafts.counts, drafts.lists) == ([], [])
    # An admin is listed the draft.
    _as(monkeypatch, "admin")
    assert [e.ref for e in _run().entries if e.kind == "curator_draft"] == [_id(1)]
    assert (drafts.counts, drafts.lists) == ([1001], [10])


def test_a_proposed_operation_is_counted_under_its_own_kind_and_names_its_source(
    monkeypatch: pytest.MonkeyPatch,
    operation_drafts: _DraftReads,
    pending_learnings: _LearningReads,
) -> None:
    """Fails when a proposed live operation is counted among an admin's learnings, whose
    tab does not review it, when its entry carries its statement or does not name the
    candidate, its live source and its operation, or when a caller below admin reaches
    its reads. A namespace's name may hold `/`, a live source's never does."""
    operation_drafts.rows = [_operation_draft(1, "team/a"), _operation_draft(2)]
    pending_learnings.rows = [
        _learning(3, source_kind=LIVE_OPERATION_DRAFT_KIND),
        _learning(4),
    ]
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "admin")
    out = _run()
    kind = next(k for k in out.kinds if k.kind == LIVE_OPERATION_DRAFT_KIND)
    assert (kind.total, kind.capped, kind.listing_role) == (2, False, "admin")
    assert (kind.settle_op, kind.settle_role) == ("learnings.review", "admin")
    assert next(k for k in out.kinds if k.kind == "learning").total == 1
    entries = [e for e in out.entries if e.kind == LIVE_OPERATION_DRAFT_KIND]
    assert [(e.target_kind, e.target_key, e.ref, e.label, e.state) for e in entries] == [
        ("live_source", "events", _id(1), f"events/proven_{1:012x}", "pending"),
        ("live_source", "events", _id(2), f"events/proven_{2:012x}", "pending"),
    ]
    assert [e.waiting_since for e in entries] == [AT + timedelta(seconds=n) for n in (1, 2)]
    assert "SELECT count()" not in out.model_dump_json()
    assert (operation_drafts.counts, operation_drafts.lists) == ([1001], [10])
    for role in ("writer", "viewer"):
        _as(monkeypatch, role)
        out = _run()
        assert [n.model_dump() for n in out.not_listed if n.kind == LIVE_OPERATION_DRAFT_KIND] == [
            {
                "kind": LIVE_OPERATION_DRAFT_KIND,
                "cause": "role",
                "listing_role": "admin",
                "code": "",
            }
        ]
    assert (operation_drafts.counts, operation_drafts.lists) == ([1001], [10])


def _correction_kind(out: NamespaceWorklistOutput) -> Any:
    return next(k for k in out.kinds if k.kind == "correction")


def _corrections(out: NamespaceWorklistOutput) -> list[Any]:
    return [e for e in out.entries if e.kind == "correction"]


def test_an_admin_binds_no_opener_and_a_writer_binds_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an admin's statement holds the opener predicate or a writer's lacks
    it, or when either reads outside the addressed namespace."""
    monkeypatch.setattr(corrections_store, "waiting_corrections", WAITING_CORRECTIONS)
    ch = _ch([]).on(CORRECTIONS, []).install(monkeypatch)
    _as(monkeypatch, "admin")
    _run()
    _as(monkeypatch, "writer")
    _run(kinds=[])
    admin, writer = ch.statements(CORRECTIONS)
    assert "opened_by" not in admin.sql
    assert "actor" not in admin.params
    assert " AND opened_by = {actor:String} AND " in writer.sql
    assert writer.params["actor"] == "human:ann"
    for statement in (admin, writer):
        assert "WHERE org = {org:String} AND namespace = {ns:String} AND " in statement.sql
        assert (statement.params["org"], statement.params["ns"]) == ("o", "n")
        # The plan states that wait are the correction record's own.
        assert statement.params["waiting"] == ["awaiting_review", "partly_applied"]
        assert "ORDER BY updated_at ASC, correction_id ASC LIMIT {n:UInt32}" in statement.sql
        assert "select_sequential_consistency = 1" in statement.sql
        # No JSON column is read.
        for column in ("inputs", "limits", "stages", "plan,", "outcomes", "reason"):
            assert column not in statement.sql
    # The call's limit, and one row for a call that only counts.
    assert (admin.params["n"], writer.params["n"]) == (10, 1)


def test_a_writer_with_no_principal_lists_no_correction_and_sends_no_statement(
    monkeypatch: pytest.MonkeyPatch, corrections: _CorrectionReads
) -> None:
    corrections.rows.append(_correction(1, interrupted=True))
    _ch([]).install(monkeypatch)
    monkeypatch.setattr(knowledge_worklist, "acting_actor", lambda: "")
    _as(monkeypatch, "writer", subject="")
    out = _run()
    kind = _correction_kind(out)
    assert (kind.total, kind.truncated, kind.capped) == (0, False, False)
    assert _corrections(out) == []
    assert all(n.kind != "correction" for n in out.not_listed)
    assert corrections.asked == []
    # With a principal the read is made, for that opener alone.
    monkeypatch.setattr(knowledge_worklist, "acting_actor", lambda: "process:bot")
    _as(monkeypatch, "writer", subject="bot")
    out = _run()
    assert (_correction_kind(out).total, len(_corrections(out))) == (1, 1)
    assert corrections.asked == [("process:bot", 10)]
    # An admin's read names no opener, with or without a principal.
    monkeypatch.setattr(knowledge_worklist, "acting_actor", lambda: "")
    _as(monkeypatch, "admin", subject="")
    assert _correction_kind(_run()).total == 1
    assert corrections.asked[-1] == (None, 10)


def test_a_writer_spelled_as_a_pipeline_actor_lists_no_correction(
    monkeypatch: pytest.MonkeyPatch, corrections: _CorrectionReads
) -> None:
    """Fails when a service account named as a pipeline is listed the corrections that
    pipeline opened, or their count."""
    corrections.rows.append(_correction(1))
    _ch([]).install(monkeypatch)
    monkeypatch.setattr(knowledge_worklist, "acting_actor", lambda: "process:curator")
    _as(monkeypatch, "writer", subject="curator")
    out = _run()
    kind = _correction_kind(out)
    assert (kind.total, kind.truncated, kind.capped) == (0, False, False)
    assert _corrections(out) == []
    assert corrections.asked == []


def test_a_partly_applied_plan_is_labelled_with_its_counts(
    monkeypatch: pytest.MonkeyPatch, corrections: _CorrectionReads
) -> None:
    """Fails when the label is not "2 of 5 plan items applied" or another state carries
    a label, or when an entry holds more than the id, the state and the two counts."""
    corrections.rows.extend(
        [
            _correction(1, plan_state="partly_applied", plan_items=5, applied_items=2),
            _correction(2, plan_state="awaiting_review", plan_items=5),
            _correction(3, interrupted=True),
        ]
    )
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "admin")
    out = _run()
    assert [(e.state, e.label) for e in _corrections(out)] == [
        ("partly_applied", "2 of 5 plan items applied"),
        ("awaiting_review", ""),
        ("interrupted", ""),
    ]
    kind = _correction_kind(out)
    assert (kind.total, kind.truncated, kind.capped) == (3, False, False)
    assert (kind.settle_op, kind.settle_role, kind.listing_role) == (
        "knowledge.corrections.apply",
        "admin",
        "writer",
    )
    assert _corrections(out)[0].model_dump() == {
        "kind": "correction",
        "target_kind": "correction",
        "target_key": "cor-00000000000000000001-01",
        "agent": "-",
        "ref": "cor-00000000000000000001-01",
        "revision": None,
        "state": "partly_applied",
        "label": "2 of 5 plan items applied",
        "waiting_since": AT + timedelta(seconds=1),
        "steward": "",
        "responsible": "",
        "steward_problem": "",
    }
    # A call that does not name the kind counts it with one row read and lists nothing.
    out = _run(kinds=["report"])
    assert (_correction_kind(out).total, _corrections(out)) == (3, [])
    assert corrections.asked == [(None, 10), (None, 1)]
    # More wait than the limit: the oldest are listed and the kind says it is cut.
    out = _run(limit=2)
    assert [e.state for e in _corrections(out)] == ["partly_applied", "awaiting_review"]
    assert (_correction_kind(out).total, _correction_kind(out).truncated) == (3, True)


def test_an_interrupted_correction_reads_interrupted_whatever_its_plan_state(
    monkeypatch: pytest.MonkeyPatch, corrections: _CorrectionReads
) -> None:
    corrections.rows.extend(
        _correction(n, interrupted=True, plan_state=state, plan_items=4, applied_items=1)
        for n, state in enumerate(("", "awaiting_review", "partly_applied"))
    )
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "admin")
    assert [(e.state, e.label) for e in _corrections(_run())] == [("interrupted", "")] * 3


def test_the_waiting_statement_uses_the_lists_interrupted_expression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the two statements spell the expression apart: each selects and
    filters by the one constant, and reads the state and the idle limit nowhere else."""
    ch = RecordingCH().on(CORRECTIONS, []).install(monkeypatch)
    asyncio.run(corrections_store.list_corrections("o", "n", limit=5, interrupted=True))
    asyncio.run(WAITING_CORRECTIONS("o", "n", opened_by=None, limit=5))
    expression = corrections_store.INTERRUPTED
    listed, waiting = (s.sql for s in ch.statements(CORRECTIONS))
    for sql in (listed, waiting):
        assert f"{expression} AS interrupted" in sql
        assert sql.count(expression) == 2
        rest = sql.replace(expression, "")
        assert "'open'" not in rest
        assert "now64" not in rest
    assert f"({expression} OR plan_state IN {{waiting:Array(String)}})" in waiting
    assert "count() OVER () AS total" in waiting


def test_a_viewer_never_reaches_the_correction_lister(
    monkeypatch: pytest.MonkeyPatch, corrections: _CorrectionReads
) -> None:
    corrections.rows.append(_correction(1, interrupted=True))
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "viewer")
    for asked in (None, ["correction"], []):
        out = _run(kinds=asked)
        assert all(k.kind != "correction" for k in out.kinds)
        assert _corrections(out) == []
        assert {"kind": "correction", "cause": "role", "listing_role": "writer", "code": ""} in [
            n.model_dump() for n in out.not_listed
        ]
    assert corrections.asked == []


def test_a_correction_read_that_raises_makes_the_kind_unavailable_and_the_rest_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fails(org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
        raise BackendUnavailableError("the store is away")

    monkeypatch.setattr(corrections_store, "waiting_corrections", fails)
    _ch([_row("conflict", 1)]).install(monkeypatch)
    _as(monkeypatch, "admin")
    out = _run()
    assert [n.model_dump() for n in out.not_listed] == [
        {
            "kind": "correction",
            "cause": "unavailable",
            "listing_role": "writer",
            "code": "BACKEND_UNAVAILABLE",
        }
    ]
    assert [k.kind for k in out.kinds] == [k.kind for k in KINDS if k.kind != "correction"]
    assert [i.kind for i in out.items] == ["conflict"]


def test_user_contradicted_kind_lists_two_author_keys(
    monkeypatch: pytest.MonkeyPatch, contradicted: list[dict[str, Any]]
) -> None:
    """Fails when a key one person contradicted is listed, when a key revised or deleted
    since is listed, or when the entry holds anything but the key, its writer and its id."""
    contradicted.extend(
        [
            _contradiction("human:ann", "deploy/target"),
            _contradiction("human:bo", "deploy/target"),
            _contradiction("human:ann", "build/tool"),
            # Two people, but the row was revised since: it holds another text.
            _contradiction("human:ann", "lint/rule", "b" * 64),
            _contradiction("human:bo", "lint/rule", "b" * 64),
            _contradiction("human:ann", "gone/key"),
            _contradiction("human:bo", "gone/key"),
        ]
    )
    asked: list[list[tuple[str, str]]] = []

    async def live(org: str, namespace: str, said: list[tuple[str, str]]) -> list[dict[str, Any]]:
        asked.append(sorted(said))
        rows = await _served_heads(org, namespace, said)
        return [r for r in rows if r["memory_key"] != "gone/key"]

    monkeypatch.setattr(user_corrections_worklist.reads, "served_heads_holding", live)
    total, capped, entries = asyncio.run(
        user_corrections_worklist.contradicted_by_users("o", "n", 5, Caller("viewer", "ann"))
    )
    assert (total, capped) == (1, False)
    assert asked == [[("deploy/target", "a" * 64), ("gone/key", "a" * 64), ("lint/rule", "b" * 64)]]
    assert [dataclasses.asdict(e) for e in entries] == [
        {
            "kind": "user_contradicted",
            "target_kind": "memory",
            "target_key": "deploy/target",
            "agent": "bot",
            "ref": _id(9),
            "revision": None,
            "state": "open",
            "label": "deploy/target",
            "waiting_since": AT,
            "steward": "",
            "responsible": "",
            "steward_problem": "",
            **NOT_UPSTREAM,
            "open_drafts": None,
            "open_count": None,
        }
    ]
    contradicted.clear()
    asked.clear()
    assert asyncio.run(
        user_corrections_worklist.contradicted_by_users("o", "n", 5, Caller("viewer", "ann"))
    ) == (0, False, [])
    assert asked == [], "no key read when no memory was contradicted by two people"


def _kind_named(out: NamespaceWorklistOutput, name: str) -> Any:
    return next(k for k in out.kinds if k.kind == name)


def test_the_proposals_are_those_memory_proposals_lists_the_caller(
    monkeypatch: pytest.MonkeyPatch, captures: _Captures
) -> None:
    """Fails when the proposal kind counts or lists a session memory another writer
    captured outside the caller's own namespace: memory.proposals and the Review queue's
    count leave it out, so the worklist would count one the caller cannot see."""
    _as(monkeypatch, "admin")
    ch = _ch([_row("proposal", 1)]).install(monkeypatch)
    captures.visible_to = "human:ann"
    _run()
    (ranking,) = [c for c in ch.calls if RANKING in c.sql]
    sql = " ".join(ranking.sql.split())
    assert (
        "if(status = 'proposed' AND (NOT (source_class = 'extracted' AND session_id != '-') "
        "OR actor = {viewer:String}), 'proposal', '')"
    ) in sql
    assert ranking.params["viewer"] == "human:ann"
    # In the caller's own namespace every proposal is counted, captures included.
    ch.calls.clear()
    captures.visible_to = None
    _run()
    (ranking,) = [c for c in ch.calls if RANKING in c.sql]
    assert "{viewer:String}" not in ranking.sql
    assert "viewer" not in ranking.params


@pytest.mark.parametrize(("auth_required", "viewer"), [(True, ""), (False, None)])
def test_the_pass_counts_a_capture_only_where_no_token_is_required(
    monkeypatch: pytest.MonkeyPatch, auth_required: bool, viewer: str | None
) -> None:
    """Fails when the curator pass, which reads with no caller, stores a proposal count
    that holds a session memory a writer captured where the deployment requires a token:
    the stored count is shown to readers who are not shown another writer's capture.
    Where no token is required the single user is shown every proposal, so the pass
    counts every one."""
    from server.identity.store import namespaces as namespaces_repo
    from server.memory.app import finding_counts
    from server.settings import settings

    async def no_row(org: str, namespace: str, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(worklist_app.capture_review, "visible_to", REAL_VISIBLE_TO)
    monkeypatch.setattr(namespaces_repo, "fetch_row", no_row)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: auth_required)
    ch = _ch([_row("proposal", 1)]).install(monkeypatch)
    asyncio.run(finding_counts._waiting("o", "n"))
    (ranking,) = [c for c in ch.calls if RANKING in c.sql]
    assert ranking.params.get("viewer") == viewer
    assert ("{viewer:String}" in ranking.sql) is auth_required


def test_the_conflict_kind_gives_its_open_conflicts(
    monkeypatch: pytest.MonkeyPatch, captures: _Captures, conflict_count: _ConflictCount
) -> None:
    """Fails when the conflict kind answers no count a person decides by (two rows that
    name each other are one conflict, as conflicts.list counts them), when it gives that
    count as `groups_total`, which a released CLI prints as changed upstreams, or when the
    count reads the caller's captures again or reads sequentially."""
    # The memory-row kinds alone: a lister's own read of the captures is not the count's.
    _table(monkeypatch)
    _as(monkeypatch, "viewer")
    _ch([_row("conflict", 1, total=4)]).install(monkeypatch)
    captures.visible_to = "human:ann"
    conflict_count.open = 2
    seen: list[bool] = []
    count_review = conflict_count.count_review

    async def plain(*args: Any, **kwargs: Any) -> tuple[int, int, int]:
        seen.append(sequential_reads_var.get())
        return await count_review(*args, **kwargs)

    monkeypatch.setattr(worklist_app.conflicts_store, "count_review", plain)
    conflict = _kind_named(_run(kinds=[]), "conflict")
    assert (conflict.total, conflict.open_conflicts, conflict.groups_total) == (4, 2, None)
    # Read once, in the request's scope, with the captures the ranking statement read.
    assert conflict_count.asked == [(request_scope(), "human:ann")]
    assert (captures.reads, seen) == (1, [False])
    # A count of other kinds alone does not read it.
    _run(kinds=["proposal"], count_only=True)
    assert len(conflict_count.asked) == 1
    # With no conflicted row the count is not read, and no conflict waits.
    _ch([]).install(monkeypatch)
    conflict = _kind_named(_run(kinds=[]), "conflict")
    assert (conflict.total, conflict.open_conflicts) == (0, 0)
    assert len(conflict_count.asked) == 1
    # No other kind has open conflicts.
    assert all(k.open_conflicts is None for k in _run(kinds=[]).kinds if k.kind != "conflict")


def test_a_duplicate_row_waits_for_an_admin_and_is_withheld_below(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the rows stored as duplicates are not counted, or are listed to
    a caller below admin, which memory.dedup_list refuses."""
    ch = _ch([_row("duplicate", 1, total=3), _row("conflict", 2)]).install(monkeypatch)
    _as(monkeypatch, "admin")
    out = _run()
    duplicate = _kind_named(out, "duplicate")
    assert (duplicate.total, duplicate.settle_op, duplicate.listing_role) == (
        3,
        "memory.dedup_resolve",
        "admin",
    )
    assert [i.memory_key for i in out.items if i.kind == "duplicate"] == ["k1"]
    (ranking,) = [c for c in ch.calls if RANKING in c.sql]
    assert "if(status = 'duplicate' AND duplicate_of != '', 'duplicate', '')" in ranking.sql
    _as(monkeypatch, "writer")
    out = _run()
    assert all(k.kind != "duplicate" for k in out.kinds)
    assert all(i.kind != "duplicate" for i in out.items)
    assert ("duplicate", "role", "admin") in [
        (n.kind, n.cause, n.listing_role) for n in out.not_listed
    ]


def test_a_learning_entry_names_the_candidate_and_its_seeder_and_no_text(
    monkeypatch: pytest.MonkeyPatch, pending_learnings: _LearningReads
) -> None:
    """Fails when the seeders' candidates are not counted beside the drafted answers, when
    an entry carries a proposed value or rationale, or when a count past the cap reads as
    whole."""
    _as(monkeypatch, "admin")
    _ch([]).install(monkeypatch)
    pending_learnings.rows = [_learning(2, source_kind="assistant_turn", agent="bot"), _learning(1)]
    out = _run(limit=5)
    kind = _kind_named(out, "learning")
    assert (kind.total, kind.capped, kind.settle_op, kind.settle_role, kind.listing_role) == (
        2,
        False,
        "learnings.review",
        "admin",
        "viewer",
    )
    entries = [e for e in out.entries if e.kind == "learning"]
    assert [(e.target_key, e.ref, e.state, e.agent) for e in entries] == [
        ("team/fact-2", _id(2), "assistant_turn", "bot"),
        ("team/fact-1", _id(1), "memory_supporters", SENTINEL),
    ]
    # An admin is counted every seeder's candidates but the drafted answers and the
    # proposed operations, kinds of their own.
    assert set(pending_learnings.excluded) == {(CURATOR_DRAFT_KIND, LIVE_OPERATION_DRAFT_KIND)}
    dumped = out.model_dump_json()
    assert "Proposed fact text" not in dumped and "Proposed rationale" not in dumped
    # The count stops one past the cap.
    pending_learnings.rows = [_learning(n) for n in range(worklist_app.CANDIDATE_COUNT_CAP + 1)]
    pending_learnings.lists.clear()
    kind = _kind_named(_run(kinds=[]), "learning")
    assert (kind.total, kind.capped) == (worklist_app.CANDIDATE_COUNT_CAP, True)
    # Counted only: no row is read.
    assert pending_learnings.lists == []


def test_a_reader_below_admin_is_counted_the_learnings_learnings_list_shows_it(
    monkeypatch: pytest.MonkeyPatch, pending_learnings: _LearningReads
) -> None:
    """Fails when a writer or a viewer is counted or listed a drafted definition, which
    learnings.list serves to an admin only, or is refused the kind it reads with that op."""
    _ch([]).install(monkeypatch)
    pending_learnings.rows = [
        _learning(3, source_kind="query_history"),
        _learning(2, source_kind="knowledge_gap"),
        _learning(1),
    ]
    for role in ("viewer", "writer"):
        _as(monkeypatch, role)
        pending_learnings.excluded.clear()
        out = _run(kinds=["learning"])
        assert _kind_named(out, "learning").total == 1
        assert [e.ref for e in out.entries] == [_id(1)]
        assert set(pending_learnings.excluded) == {PRIVATE_CANDIDATE_KINDS}
    assert CURATOR_DRAFT_KIND in PRIVATE_CANDIDATE_KINDS
    _as(monkeypatch, "admin")
    assert _kind_named(_run(kinds=[]), "learning").total == 3
    # The stored count is an admin's, so the findings history shows it to an admin alone.
    assert "worklist.learning" not in (shown_worklist(Caller("writer", "w")) or [])


def test_the_learning_statements_share_a_predicate_and_list_the_newest_first() -> None:
    """Fails when the count and the list disagree, when a seeder the caller is not shown
    is counted, when the list is not in learnings.list's order (which `loom learnings
    show` reads), or when the list selects a candidate's text."""
    ch = RecordingCH().on("count() AS n", [{"n": 0}]).on(DRAFTS, [])
    asyncio.run(LEARNING_COUNT("o", "n", excluded=PRIVATE_CANDIDATE_KINDS, limit=1001, ch=ch))
    asyncio.run(LEARNING_ROWS("o", "n", excluded=PRIVATE_CANDIDATE_KINDS, limit=10, ch=ch))
    count, rows = ch.calls
    assert (
        _where(count.sql)
        == _where(rows.sql)
        == (
            "org = {org:String} AND namespace = {ns:String} "
            "AND source_kind NOT IN {excluded:Array(String)} AND status = 'pending'"
        )
    )
    excluded = list(PRIVATE_CANDIDATE_KINDS)
    assert count.params == {"org": "o", "ns": "n", "excluded": excluded, "lim": 1001}
    sql = " ".join(rows.sql.split())
    select = sql.split(" FROM loom.learnings_queue", 1)[0]
    assert select == (
        "SELECT toString(candidate_id) AS candidate_id, memory_key, agent, source_kind, proposed_at"
    )
    assert "ORDER BY proposed_at DESC, candidate_id DESC" in sql


def test_a_discussion_decision_is_listed_as_the_review_queue_lists_it_by_default(
    monkeypatch: pytest.MonkeyPatch, decision_queue: _DecisionQueue
) -> None:
    """Fails when the decisions that wait for a person are not counted, when the count is
    not the review queue's default view (every mined origin and the recorded decisions,
    its default kinds, the last 30 days), or when it reads the caller's items."""
    monkeypatch.setattr(worklist_app, "utc_now", lambda: datetime(2026, 3, 1, tzinfo=UTC))
    _as(monkeypatch, "viewer")
    _ch([]).install(monkeypatch)
    decision_queue.keys = [_decision_key(1), _decision_key(2, "chat")]
    out = _run(limit=1)
    kind = _kind_named(out, "discussion_decision")
    assert (kind.total, kind.truncated, kind.settle_op, kind.settle_role) == (
        2,
        True,
        "decision.review",
        "writer",
    )
    assert [(e.target_key, e.ref, e.state, e.target_kind, e.agent) for e in out.entries] == [
        ("decision:topic-1", _id(1), "unconfirmed", "memory", EXTRACTOR_AGENT)
    ]
    assert out.entries[0].waiting_since == AT + timedelta(minutes=1)
    (asked, *_) = decision_queue.filters
    assert asked.origins == (*MINED_ORIGINS, "recorded") and asked.kinds == DEFAULT_KINDS
    assert asked.since == datetime(2026, 1, 30, tzinfo=UTC)
    assert not asked.participant_mine
    assert decision_queue.aliases == [()]
    assert decision_queue.limits == [1]
    # The Review queue's badge reads the count alone: no entry, and no page to merge.
    out = _run(kinds=["discussion_decision"], count_only=True)
    assert [(k.kind, k.total) for k in out.kinds] == [("discussion_decision", 2)]
    assert (out.entries, out.not_listed) == ([], [])


def test_the_discussion_kind_is_unavailable_while_a_replica_reads_no_review_record(
    monkeypatch: pytest.MonkeyPatch, decision_queue: _DecisionQueue
) -> None:
    """Fails when a fleet mid-upgrade answers a count of 0, or fails the whole call."""
    _as(monkeypatch, "viewer")
    _ch([]).install(monkeypatch)
    decision_queue.ready = False
    out = _run()
    assert all(k.kind != "discussion_decision" for k in out.kinds)
    assert ("discussion_decision", "unavailable", "OVERLOADED") in [
        (n.kind, n.cause, n.code) for n in out.not_listed
    ]
    assert decision_queue.limits == []


def test_an_owner_who_left_is_listed_to_a_writer_with_the_count_of_open_decisions(
    monkeypatch: pytest.MonkeyPatch, owners_who_left: _OwnersWhoLeft
) -> None:
    """Fails when the open decisions of an owner who left are not one entry per person
    with the count, when the entry is not named by the owner as the decision quotes them,
    when the count is served on an entry of another kind, or when the count of people
    is cut to the limit."""
    _as(monkeypatch, "writer")
    _ch([]).install(monkeypatch)
    owners_who_left.counts.extend([_left(1, 3), _left(2, 1)])
    owners_who_left.names = {"decision:topic-1": "Ann Lee"}
    out = _run(kinds=["decision_owner_inactive"], limit=1)
    kind = _kind_named(out, "decision_owner_inactive")
    assert (kind.total, kind.truncated, kind.settle_op, kind.settle_role) == (
        2,
        True,
        "decision.review",
        "writer",
    )
    (entry,) = out.entries
    assert (entry.label, entry.open_count, entry.target_kind, entry.target_key) == (
        "Ann Lee",
        3,
        "memory",
        "decision:topic-1",
    )
    # The oldest decision's id and writer: what decision.review and `loom review show` take.
    assert (entry.ref, entry.agent) == ("id-1", "bot")
    assert entry.waiting_since == AT
    assert '"open_count":3' in entry.model_dump_json()
    # The second person's oldest decision quotes no owner: the entry says who it is for.
    out = _run(kinds=["decision_owner_inactive"], limit=5)
    assert [(e.label, e.open_count) for e in out.entries] == [
        ("Ann Lee", 3),
        (decision_owners_app.UNNAMED, 1),
    ]
    # The count is sent whenever it is set, an entity kind's as before, and an entry of a
    # kind that keeps none answers as before: no count key at all.
    suggested = WorklistEntry(**{**vars(_entry(ENTITY_SUGGESTION, 1)), "open_count": 2})
    assert suggested.model_dump()["open_count"] == 2
    other = WorklistEntry(**vars(_entry("stale_section", 1)))
    assert "open_count" not in other.model_dump()


@pytest.mark.usefixtures("trust_reads")
@pytest.mark.parametrize(
    ("row_class", "record_class", "named"),
    [
        ("derived", "external", "external"),
        ("asserted", "imported", "imported"),
        # A row that stores no class is read as copied text, `imported` over `external`.
        ("", "external", "imported"),
        ("", "derived", "imported"),
        # A record that stores no class, and no record: the class the row stores.
        ("", "", ""),
        ("", None, ""),
        ("derived", None, "derived"),
    ],
)
def test_a_listed_decision_names_the_class_its_record_is_read_by(
    monkeypatch: pytest.MonkeyPatch,
    records: SimpleNamespace,  # noqa: F811
    row_class: str,
    record_class: str | None,
    named: str,
) -> None:
    """A decision row that waits under a kind, with the people of its writer's active
    record. Fails when the item serves the people of a record a copy wrote under the
    class its row stores, when a row that stores no class is named `external` under such
    a record, or when a row with no record, or one whose record stores no class, names
    another class than the one it stores."""
    _as(monkeypatch, "writer")
    waiting = _row("proposal", 1, memory_type="decision", source_class=row_class)
    if record_class is not None:
        records.by_ns = {"n": [_classed_record(waiting, record_class)]}
    _ch([waiting]).install(monkeypatch)
    (item,) = _run(kinds=["proposal"]).items
    assert (item.kind, item.memory_type, item.source_class) == ("proposal", "decision", named)
    assert item.owner == (None if record_class is None else "Ben Lee")
    assert records.calls == [("n", ["k1"])]


@pytest.mark.parametrize("sensitivity", ["high", "normal"])
def test_a_high_decision_that_waits_carries_no_people_and_no_check_flag(
    monkeypatch: pytest.MonkeyPatch,
    trust_reads: SimpleNamespace,  # noqa: F811
    records: SimpleNamespace,  # noqa: F811
    sensitivity: str,
) -> None:
    """A mined decision that waits under a kind, as the ranking statement reads it: its
    edge flags a word of its outcome, and its active record, which a copy wrote, names
    who decided, who owns it and when it is due. An item holds no value, and the list
    writes no audit row. Fails when the handler lists a `high` decision with its people,
    a check flag or its record's class, or one that is not `high` without them."""
    _as(monkeypatch, "writer")
    mined = {"agent": EXTRACTOR_AGENT, "user_id": "-", "session_id": "-"}
    waiting = _row("proposal", 1, memory_type="decision", source_class="derived", **mined)
    waiting["sensitivity"] = sensitivity
    _minute(trust_reads, records, {**waiting, "namespace": "n", "memory_id": _id(1)})
    _ch([waiting]).install(monkeypatch)
    (item,) = _run(kinds=["proposal"]).items
    assert (item.memory_id, item.memory_key, item.memory_type) == (_id(1), "k1", "decision")
    assert (item.sensitivity, item.origin) == (sensitivity, "meeting")
    people = (item.decision_maker, item.owner, item.due)
    if sensitivity == "high":
        assert (people, item.check_flags, item.source_class) == ((None, None, None), [], "derived")
    else:
        assert people == ("Ana Ruiz", "Ben Lee", date(2026, 12, 1))
        assert [f.text for f in item.check_flags or []] == ["18"]
        assert item.source_class == "external"


@pytest.mark.usefixtures("trust_reads")
@pytest.mark.parametrize("recorded", [False, True], ids=["no_record", "a_record_with_no_class"])
@pytest.mark.parametrize("explain", [False, True], ids=["lean", "whole"])
def test_an_item_whose_row_stores_no_class_is_fenced_as_copied_text_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
    records: SimpleNamespace,  # noqa: F811
    recorded: bool,
    explain: bool,
) -> None:
    """A decision row that waits under a kind and stores no class, with no record and
    under a record that stores none, read over MCP. The item names the class its row
    stores, '', which a lean answer leaves out, and the fence reads it as copied text, as
    `memory.get` names `imported` for the same row: its type and its record's people are
    fenced as data in the text block and in `structuredContent`. Fails when either reaches
    a model as written, or when the item names another class than the one stored."""
    from server.memory.domain import prompt_fence
    from server.transport import mcp_tools
    from tests.unit.test_untrusted_fence import _claude_code

    nonce = "0a1b2c3d"
    _as(monkeypatch, "writer")
    # Stored in the namespace the call names: the record is read under it.
    waiting = _row("proposal", 1, memory_type="decision", source_class="", namespace="team")
    if recorded:
        records.by_ns = {"team": [_classed_record(waiting, "")]}
    _ch([waiting]).install(monkeypatch)
    monkeypatch.setattr(prompt_fence, "new_nonce", lambda *parts: nonce)
    call = _claude_code(monkeypatch)
    try:
        result = call("loom_namespace_worklist", {"kinds": ["proposal"], "explain": explain})
    finally:
        mcp_tools._INSTRUCTED.clear()

    fenced = {"memory_type": "decision"}
    if recorded:
        fenced |= {"decision_maker": "Ana Ruiz", "owner": "Ben Lee"}
    note, _, text = result["content"][0]["text"].partition("\n")
    assert note == prompt_fence.UNTRUSTED_NOTE
    for sent in (result["structuredContent"], json.loads(text)):
        (item,) = sent["items"]
        assert (item["kind"], item["memory_key"]) == ("proposal", "k1")
        assert {k: item.get(k) for k in fenced} == {
            k: prompt_fence.fence_data(k, v, nonce) for k, v in fenced.items()
        }
        assert item.get("source_class", "") == "" and ("source_class" in item) is explain
        assert item.get("owner_basis") == ("reviewed" if recorded else None)


def test_an_owner_a_copied_decision_quotes_is_served_with_its_class_and_fenced_over_mcp(
    monkeypatch: pytest.MonkeyPatch, owners_who_left: _OwnersWhoLeft
) -> None:
    """Fails when the entry of an owner who left does not name the copied class of the
    decision its label quotes, when the fence an MCP answer passes through leaves that
    label as it is, or when an entry over a decision written in Loom names a class or is
    fenced."""
    from server.memory.domain.prompt_fence import fence_untrusted

    _as(monkeypatch, "writer")
    _ch([]).install(monkeypatch)
    owners_who_left.counts.extend([_left(1, 3), _left(2, 1)])
    owners_who_left.names = {"decision:topic-1": "Ann Lee", "decision:topic-2": "Bo Chen"}
    owners_who_left.classes = {"decision:topic-1": "external"}
    out = _run(kinds=["decision_owner_inactive"], limit=5)
    copied, written = out.entries
    assert (copied.label, copied.source_class) == ("Ann Lee", "external")
    assert (written.label, written.source_class) == ("Bo Chen", None)
    served = out.model_dump(mode="json")
    assert [e.get("source_class") for e in served["entries"]] == ["external", None]
    assert "source_class" not in served["entries"][1]
    fenced, count = fence_untrusted(served, "0a1b2c3d")
    assert count == 1
    assert fenced["entries"][0] == served["entries"][0] | {
        "label": "<<data label 0a1b2c3d>>\nAnn Lee\n<</data 0a1b2c3d>>"
    }
    assert fenced["entries"][1] == served["entries"][1]


def test_an_owner_who_left_is_not_listed_to_a_viewer_and_a_directory_failure_fails_the_kind(
    monkeypatch: pytest.MonkeyPatch, owners_who_left: _OwnersWhoLeft
) -> None:
    """Fails when a viewer learns who left or how many of the namespace's decisions they
    own, or when a directory that cannot be read answers that nobody left, or fails the
    whole call. A viewer is listed the kind, for the private decisions they review, and
    counts none of the namespace's own."""
    _ch([]).install(monkeypatch)
    owners_who_left.counts.append(_left(1, 3))
    _as(monkeypatch, "viewer")
    out = _run()
    assert _kind_named(out, "decision_owner_inactive").total == 0
    assert all(e.kind != "decision_owner_inactive" for e in out.entries)
    _as(monkeypatch, "writer")
    owners_who_left.error = BackendUnavailableError("the directory read failed")
    out = _run()
    assert all(k.kind != "decision_owner_inactive" for k in out.kinds)
    assert ("decision_owner_inactive", "unavailable") in [(n.kind, n.cause) for n in out.not_listed]
    assert any(k.kind == "conflict" for k in out.kinds)


def test_the_suggestion_kind_says_why_no_suggestion_is_made(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the `link_suggestion` kind leaves out why the pass makes no suggestion,
    when another kind says it, when a call reads it more than once, or when a call that
    counts no suggestion reads it."""
    asked: list[tuple[str, str]] = []

    async def paused(org: str, namespace: str) -> str | None:
        asked.append((org, namespace))
        return "cost_cap"

    monkeypatch.setattr(link_suggestions, "paused_reason", paused)
    _as(monkeypatch, "viewer")
    _ch([]).install(monkeypatch)
    out = _run(kinds=[])
    assert [(k.kind, k.paused_reason) for k in out.kinds if k.paused_reason is not None] == [
        (LINK_SUGGESTION, "cost_cap")
    ]
    counted = _run(kinds=[LINK_SUGGESTION], count_only=True)
    assert [(k.kind, k.total, k.paused_reason) for k in counted.kinds] == [
        (LINK_SUGGESTION, 0, "cost_cap")
    ]
    # Listed, the kind's entries read no paused reason of their own: one read a call.
    listed = _run(kinds=[LINK_SUGGESTION])
    assert [(k.kind, k.paused_reason) for k in listed.kinds if k.paused_reason is not None] == [
        (LINK_SUGGESTION, "cost_cap")
    ]
    assert asked == [("o", "n")] * 3
    # A count of other kinds alone does not read it, nor does a kind that could not be read.
    _run(kinds=["proposal"], count_only=True)

    async def fails(org: str, namespace: str, **_: Any) -> int:
        raise BackendUnavailableError("the store is away")

    monkeypatch.setattr(suggestions_store, "pending_count", fails)
    unread = _run(kinds=[LINK_SUGGESTION], count_only=True)
    assert (unread.kinds, [n.kind for n in unread.not_listed]) == ([], [LINK_SUGGESTION])
    assert len(asked) == 3


STORE = names_replaced.RowRef("n", "bot", "-", "-", "decisions/store")
REPLACED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
REDIS = "Export `REDIS_URL` before the tests."


class _NamingNotes:
    """The live memories of the namespace that name Redis, which `decisions/store` was about
    until it was replaced: those a test adds. Every candidate is confirmed. `delay` is how
    long a name's read takes; `judged_at` when the namespace's list was last judged whole."""

    def __init__(self) -> None:
        self.rows: dict[Any, MemoryRow] = {}
        self.delay = 0.0
        self.judged_at = 0.0

    def add(
        self,
        key: str,
        *,
        session_id: str = "-",
        tags: tuple[str, ...] = (),
        source_class: str = "",
    ) -> None:
        row = MemoryRow(
            memory_id=_id(len(self.rows)),
            org="o",
            namespace="n",
            agent="bot",
            user_id="ada",
            session_id=session_id,
            memory_key=key,
            memory_type="semantic",
            value=REDIS,
            value_text=json.dumps(REDIS),
            confidence=1.0,
            version=1,
            pinned=False,
            created_at=AT,
            expires_at=None,
            tags=list(tags),
            source_class=source_class,
        )
        self.rows[("bot", "ada", session_id, key)] = row

    async def listed(self, org: str, namespace: str) -> names_replaced.Listed:
        (name,) = replaced_names.dropped("Sessions live in Redis.", None)
        replacement = names_replaced.Replacement(
            decision=STORE,
            memory_id=_id(99),
            version=1,
            stood=REPLACED_AT,
            at=REPLACED_AT,
            change="set_aside",
            stands=STORE,
            stands_id=_id(99),
            stands_sha="",
            repos=(),
            names=(name,),
        )
        judged = names_replaced.Judged(None, (replacement,))
        return names_replaced.Listed({(STORE[1:], _id(99)): judged}, float("inf"), self.judged_at)

    async def read_use(self, *_: Any) -> list[Any]:
        await asyncio.sleep(self.delay)
        return list(self.rows)

    async def rows_today(self, _org: str, _ns: str, ids: Any) -> dict[Any, MemoryRow]:
        return {i: self.rows[i] for i in ids}

    async def confirm(self, _org: str, _ns: str, asked: Any, *_: Any, **__: Any) -> Any:
        return asked, False


@pytest.fixture
def naming(monkeypatch: pytest.MonkeyPatch) -> _NamingNotes:
    notes = _NamingNotes()
    for name in ("listed", "read_use", "confirm"):
        monkeypatch.setattr(names_replaced_worklist, name, getattr(notes, name))
    monkeypatch.setattr(names_replaced_worklist.past_time, "rows_today", notes.rows_today)
    _ch([]).install(monkeypatch)
    return notes


def test_a_memory_that_names_a_replaced_decision_is_listed_with_its_whole_identity(
    naming: _NamingNotes,
) -> None:
    """Fails when an entry leaves out the writer identity, so *Open* finds the copy of
    another session, or the memory's class, by which the MCP fence tells a copied memory's
    mark, or when a person's private note is in the namespace's queue."""
    naming.add("setup/tests", session_id="s1", source_class="imported")
    naming.add("setup/private", tags=("private-to:team",))
    out = _run(kinds=["names_replaced"])
    (entry,) = [e.model_dump() for e in out.entries]
    assert (entry["target_key"], entry["agent"]) == ("setup/tests", "bot")
    assert (entry["user_id"], entry["session_id"]) == ("ada", "s1")
    assert (entry["ref"], entry["state"], entry["source_class"]) == (
        _id(0),
        "set_aside",
        "imported",
    )
    assert entry["replaced"]["text"].startswith("names `REDIS_URL`; a decision about Redis was")
    assert entry["replaced"]["memory_key"] == "decisions/store"
    assert "upstream" not in entry


def test_twenty_memories_that_name_one_decision_count_as_one_group(naming: _NamingNotes) -> None:
    """Fails when the badge counts a decision once a memory, or a count stops at the entries
    a list returns."""
    for n in range(20):
        naming.add(f"setup/{n:02}")
    listed = _run(kinds=["names_replaced"], limit=5)
    assert [e.target_key for e in listed.entries] == [f"setup/{n:02}" for n in range(5)]
    counted = _run(kinds=["names_replaced"], count_only=True)
    assert counted.entries == []
    for out in (listed, counted):
        kind = out.kinds[-1]
        assert (kind.total, kind.groups_total, kind.capped) == (20, 1, False)


def test_a_count_builds_no_entry_and_a_list_only_those_it_returns(
    monkeypatch: pytest.MonkeyPatch, naming: _NamingNotes
) -> None:
    """Fails when each read of the badge builds the mark of every memory and drops them all."""
    built: list[str] = []

    def mark(c: Any, form: str) -> Any:
        built.append(c.row.ref.memory_key)
        return names_replaced.mark(c, form)

    monkeypatch.setattr(names_replaced_worklist, "mark", mark)
    for n in range(5):
        naming.add(f"setup/{n}")
    _run(kinds=["names_replaced"], count_only=True)
    assert built == []
    _run(kinds=["names_replaced"], limit=2)
    assert built == ["setup/0", "setup/1"]


def test_a_list_still_being_built_answers_a_floor(naming: _NamingNotes) -> None:
    """Fails when the decisions a process judged so far are counted as all of them, or what
    they mark is not listed."""
    naming.add("setup/tests")
    naming.judged_at = -math.inf
    out = _run(kinds=["names_replaced"])
    kind = out.kinds[-1]
    assert (kind.total, kind.groups_total, kind.capped) == (1, 1, True)
    assert [e.target_key for e in out.entries] == ["setup/tests"]


@pytest.mark.parametrize("left_s", [0.35, 0.1])
def test_a_slow_kind_before_it_leaves_the_replaced_decisions_a_capped_count(
    monkeypatch: pytest.MonkeyPatch, naming: _NamingNotes, left_s: float
) -> None:
    """Fails when the last kind reads past what the others left of the call's budget."""
    naming.add("setup/tests")
    naming.delay = 5.0
    monkeypatch.setattr(names_replaced_worklist, "request_time_left_s", lambda _op: left_s)
    started = time.monotonic()
    out = _run(kinds=["upstream_changed", "names_replaced"])
    assert time.monotonic() - started < 1.0
    read = {k.kind: (k.total, k.capped) for k in out.kinds}
    assert (read["upstream_changed"], read["names_replaced"]) == ((0, False), (0, True))


def test_entity_suggestions_count_their_kinds_and_each_kinds_open_suggestions(
    monkeypatch: pytest.MonkeyPatch, entity_suggestions: list[tuple[str, int, datetime]]
) -> None:
    """Fails when the kind's total counts suggestions rather than entity kinds, when the
    open suggestions of them all are not `open_total`, or when an entry of another kind
    pays for an `open_count` it never fills."""
    _ch([]).install(monkeypatch)
    _as(monkeypatch, "admin")
    entity_suggestions += [("person", 3, AT), ("service", 1, AT + timedelta(hours=1))]
    out = _run(kinds=["entity_suggestion"])
    kind = _kind_named(out, "entity_suggestion")
    assert (kind.total, kind.open_total, kind.settle_op, kind.listing_role) == (
        2,
        4,
        "entity.decide",
        "admin",
    )
    served = out.model_dump(mode="json")
    assert [(e["target_key"], e["open_count"]) for e in served["entries"]] == [
        ("person", 3),
        ("service", 1),
    ]
    assert {k["kind"] for k in served["kinds"] if k.get("open_total") is not None} == {
        "entity_suggestion"
    }
    # An entry of a kind that keeps no count leaves the key out.
    other = WorklistEntry(
        kind="report",
        target_kind="document",
        target_key="a.md",
        agent="-",
        ref="r1",
        revision=None,
        state="open",
        label="a",
        waiting_since=AT,
    )
    assert "open_count" not in other.model_dump(mode="json")


async def test_the_unadmitted_owner_entry_counts_the_mirror_and_says_when_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `decision_owner_unadmitted` reads the caller's spellings for a collection
    with no live mirror, does not read the mirror it has, or serves a count whose read
    stopped at its bound as exact."""
    from server.memory.app import decision_review_rights
    from server.memory.app.decision_review_rights import Waiting
    from server.memory.app.decision_trust import CallerIds

    mirror = "acl-" + "cd" * 12
    live: dict[str, str] = {}
    read: list[tuple[str, str, bool]] = []
    found: list[tuple[list[Waiting], tuple[datetime, str, str] | None]] = []

    async def item_mirror(org: str, collection: str) -> str:
        return live.get(collection, "")

    async def caller_ids(org: str, actor: Any) -> CallerIds:
        if not live:
            raise AssertionError("no spellings for a collection with no live mirror")
        return CallerIds(("ann@example.com",), frozenset())

    async def unadmitted_owners(
        org: str, collection: str, ns: str, *, writes: bool, **kw: Any
    ) -> tuple[list[Waiting], tuple[datetime, str, str] | None]:
        assert kw.get("after") is None  # the entry counts from the newest
        read.append((collection, ns, writes))
        return found[0]

    monkeypatch.setattr(worklist_app.decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(worklist_app, "caller_ids", caller_ids)
    monkeypatch.setattr(decision_review_rights, "unadmitted_owners", unadmitted_owners)
    viewer = Caller("viewer", "ann")
    assert await worklist_app._owners_unadmitted("o", "n", 5, viewer) == (0, False, [])
    live["n"] = mirror
    found.append(([], None))
    assert await worklist_app._owners_unadmitted("o", "n", 5, viewer) == (0, False, [])
    later = Waiting("decision:a", "m-1", AT + timedelta(hours=1))
    found[0] = ([later, Waiting("decision:b", "m-2", AT)], (AT, "decision:b", "m-2"))
    total, _, (entry,) = await worklist_app._owners_unadmitted("o", "n", 5, viewer)
    assert read == [("n", mirror, False)] * 2
    assert (total, entry.state, entry.open_count, entry.waiting_since) == (1, "capped", 2, AT)
    assert (entry.target_key, entry.ref, entry.label) == (
        "",
        "",
        "Decisions whose owner lost access",
    )
    found[0] = ([later], None)
    _, _, (entry,) = await worklist_app._owners_unadmitted("o", "n", 5, Caller("writer", "ann"))
    assert (read[-1][2], entry.state, entry.open_count) == (True, "open", 1)
