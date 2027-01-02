"""Run ledger handlers (`run.begin`, `run.complete`, `run.get`, `run.reliance`,
`run.list`, `run.grade`, `run.retract_credit`).

One row per agent execution in `loom.agent_runs` (ReplacingMergeTree on
org/namespace/run_id). begin inserts it active; complete re-inserts the same
row terminal, preserving `started_at` so the pair collapses under FINAL.

Everything else about a run is DERIVED at read time from tables that already
carry `run_id` / `session_id` — loom.memory (what it wrote / observed),
loom.search_trace_log (what it recalled), loom.agent_turn_usage (what it
cost) — so the ledger stays one small row and never disagrees with the
planes it summarises. The statements live in `server.tasks.store.runs`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, get_args

from server.auth.fail_closed import note_answered_unverified, noting_unverified
from server.code.app.coding_session_reach import session_reach
from server.code.domain.clients import PLUGIN_HOOK_CLIENTS
from server.core import audit_label, label_scope, org_registry, request_work, turn_labels
from server.core.background import bounded_gather
from server.core.ch import (
    get_client,
    op_named,
    sequential_reads,
    statement_timeout,
    stops_when_cut,
)
from server.core.datetimes import UNIX_EPOCH, iso_utc_ms, to_naive_utc, to_naive_utc_second
from server.core.datetimes import naive_utc_now as _now
from server.core.diagnostics import private_work
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    IdentityIncompleteError,
    NotFoundError,
    ValidationError,
)
from server.core.naming import SENTINEL, WILDCARD_REFUSED, named, names_session, shadow_of
from server.identity.app.request_scope import request_narrowed, request_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.knowledge.app import copy_freshness, source_claims
from server.knowledge.app.readable import readable_namespaces
from server.memory.app import (
    key_holders,
    private_echo,
    private_notes,
    run_feedback,
    run_reads,
    run_retention,
)
from server.memory.app.labels import NO_LINE, Line, WriteContext, line_label, one_call
from server.memory.app.search import pg_validation
from server.memory.domain import labels
from server.memory.domain.decision_schema import is_item_key
from server.memory.domain.read_receipts import DOCUMENT, MEMORY, SKILL
from server.memory.domain.run_reads import PARENT_CHAIN_MAX
from server.memory.domain.search_types import KeyRowsPastCeiling, TraceHit
from server.memory.domain.trust import subject_of
from server.observability import degradations
from server.observability.budget_shape import note_budget_shape
from server.observability.budgets import judged_budget_ms
from server.observability.invocation import call_transport
from server.observability.run_context import claim_stamped, current_session_run, set_ledger_run
from server.operations.read_projection import project_rows, resolve
from server.settings import settings
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.tasks.api.models_run import (
    MEMORIES_USED_MAX,
    PrivateSignal,
    Requirement,
    RunBeginInput,
    RunBeginOutput,
    RunCompleteInput,
    RunCompleteOutput,
    RunGetInput,
    RunGetOutput,
    RunGradeInput,
    RunGradeOutput,
    RunGradeProposal,
    RunListInput,
    RunListOutput,
    RunRelianceInput,
    RunRelianceItem,
    RunRelianceOutput,
    RunRelianceRevision,
    RunRetractCreditInput,
    RunRetractCreditOutput,
    RunRow,
)
from server.tasks.app import per_item, run_as_served, run_text
from server.tasks.app.run_privacy import (
    STORE_WRITES,
    decide_pass_figures,
    hide_store_writes,
    stamp_store_writes,
    withhold_pass_figures,
)
from server.tasks.domain.budgets import budgets_exceeded
from server.tasks.domain.reliance import Reliance, Reported, Served, reliance, reported_entries
from server.tasks.domain.run_summary import (
    DONE_CHARS,
    DROPPED_CHARS,
    FROM_BRIEF,
    REQUIREMENT_CHARS,
    brief_summary,
    requirements_json,
    stored_requirements,
    summary_json,
)
from server.tasks.domain.session_runs import (
    PASS_AGENT,
    PASS_ENVIRONMENT,
    PASS_GOAL,
    PASS_VERSION_BASE,
    REQUEST_GOAL,
    SESSION_RUN,
    is_curator_run_id,
    is_pass_run_id,
    is_request_run_id,
    is_reserved_run_id,
    pass_run_id,
    request_run_id,
    session_run_of,
)
from server.tasks.domain.states import RunStatus
from server.tasks.store import run_state
from server.tasks.store import runs as runs_store
from server.tasks.store.rows import RunLedgerRow

if TYPE_CHECKING:
    from server.memory.app.proposals import PolicyDecision

log = logging.getLogger(__name__)

_METADATA_LIMIT = 8_000
# The metadata key a close writes the retain mode it applied under. Only the server's
# value stands on a closed run: a close writes it over one a client sent.
RETAIN = "retain"
# The metadata key that names a close the server made (`idle`, `mcp_idle`,
# `mcp_session_end`). Only the server writes it: its client's close replaces a run the
# idle sweep closed (`idle`), no client's close lands on an MCP session's run, and a
# later close adds to a run closed without it (`_complete`).
CLOSED_BY = "closed_by"
# Why the server closes an MCP session's run; that close's `closed_by` is `mcp_<reason>`.
SessionCloseReason = Literal["idle", "session_end"]
# The `closed_by` values the server writes. Any other stored value marks a client's close.
SERVER_CLOSES = frozenset({"idle", *(f"mcp_{r}" for r in get_args(SessionCloseReason))})
# The metadata key that counts the client's closes of a run once there is more than one. A
# close after the first keeps the first one's status and replaces the response (when it
# sends one), the end time and the length (`_complete`), so the run's page says so. Only
# the server writes it: one a client sends is dropped.
CLOSES = "closes"
# The metadata keys a coding client labels its own recall with, and how each is read.
_RECALL_LABELS: Final = {
    "plugin_version": turn_labels.plugin_version_text,
    "recall_mode": turn_labels.mode_word,
    "recall_arm": turn_labels.arm_word,
}
# The metadata keys of the memories the run's client reported as misleading and as likely
# used. Only the server writes them, and a run row answers them as `misled` and
# `likely_used`.
MISLED = "memories_misled"
LIKELY_USED = "memories_likely_used"
# The metadata key of the memories the session's tools served, which a client may send too.
RECALLED = "recalled_keys"
# The fields of a report that are plain lists of memory keys.
_KEY_FIELDS: Final = ("memories_used", "memories_misled", "memories_likely_used", "recalled_keys")
# The lists of a run row that name the keys its client reported, and with them the one that
# names the keys its close counted as written. Such a key names no row, so a read serves it
# by the rule of a recalled key (`_served_recalled`): only to a caller whose labels hide no
# row of the namespace, and while every row stored at the key is one the caller reads
# (`_keep_served`). The caller who stored them may read rows the reader does not.
_REPORTED_LISTS: Final = ("memories_used", "misled", "likely_used")
_STORED_LISTS: Final = (*_REPORTED_LISTS, "memories_written")
# The least time the judgment of the keys a run.list page or a run.reliance answer stores is
# given when the op's budget is already spent: one statement over a small page's keys on a
# namespace of a million rows.
# not a setting: the op's latency budget sets the rest
_STORED_KEYS_MIN_S: Final = 0.1
# What the wait for Postgres of run.list and run.reliance leaves of its time for the
# barrier's read before the wait and, past the wait's cap, the reads after it
# (`wait_searchable` ends its last pause at the cap, then reads the backlog twice), so a wait
# at the barrier past its cap ends on its own, recorded in `loom.pg.search_wait_ms`, before
# the request's deadline cuts it. That covers the barrier's part alone: a name the caller's
# scope reads in part, the shadow always, waits through `admit_readable`, which records no
# wait and moves its end on by the time of its probe and its statement, so the request's
# deadline bounds it. The three statements took 1.4 ms (p99 2.2 ms) on a local Postgres, each
# on an idle connection of the pool; the rest is room for a network's round trips and a wait
# for a connection. The cost: the wait gets about 165 ms of run.list's default 200 ms budget
# where the deadline alone allowed about 190, and lag between the two answers unread.
_STORED_KEYS_WAIT_RESERVE_S: Final = 0.025  # not a setting: three statements' round trips
# The most distinct keys a run.list page's stored lists, or a run.reliance answer's memory
# items and stored report, are judged by, and the most items run.reliance's receipt read
# takes for the judgment; past it they answer unread. The judgment's work on the event loop
# grows with the keys (their encoding, the rows they answer, each row's label test, each
# key's verdict) and runs between awaits, where no deadline cuts it: its longest stall of
# the loop was about 45 ms at 5,000 keys on a loaded machine, and 100 ms at 10,000. A page
# judges at most what one page of a run's trace hits does (`key_holders.TRACE_KEYS_PAGE`).
STORED_KEYS_JUDGED_MAX: Final = 5_000  # not a setting: a scale bound
# How many namespaces of a run.reliance answer have their keys judged at once. Each
# judgment is a few round trips (the key read, the shadow's live label sets, its rows of
# other sets) and about 30 ms of a small namespace's work, so eight namespaces judged one
# after another took about 230 ms, past what the budget leaves, and side by side about
# 80 ms. The cost: up to this many of one request's statements in flight on the ClickHouse
# pool, and under the Postgres authority each judgment's read of the live label sets
# (`namespace_labels.live_set_ids`) holds a Postgres connection too, so up to this many of
# the default 20 (`pg_pool_max_size`).
_JUDGED_AT_ONCE: Final = 8  # not a setting: a bound on one request's share of the pool
# How long an answer waits for a person's private notes to be credited, or for the credit to
# be taken back.
# not a setting: only a store that is down takes longer
_PRIVATE_WRITE_S: Final = 5.0
# How long before a run's start the trace log is read for the run's searches: the servers
# that stamp a run's start and a search's time each read their own clock.
# not a setting: a bound on the clock skew between servers, not a policy
_TRACE_CLOCK_MARGIN: Final = timedelta(seconds=60)
# The metadata key that says who ends a run with a coding plugin's `environment`
# (`_hook_began`): true, its agent, which began it over MCP; false, written once a begin is
# sent again on it, the plugin, whose hook began it over HTTP.
BEGUN_OVER_MCP = "begun_over_mcp"
# What a client's metadata cannot set on a run.
_SERVER_KEYS = frozenset({SESSION_RUN, BEGUN_OVER_MCP, CLOSED_BY, CLOSES, MISLED, LIKELY_USED})

# One idle-sweep pass: how many runs each of its two legs closes at most, how many at
# once, and how long the pass starts new closes for (the worker's deadline is twice this).
IDLE_CLOSE_BATCH = 500
IDLE_CLOSES_AT_ONCE = 8
IDLE_CLOSE_BUDGET_S = 120.0
# A session run's first begin writes this minus its start (in ns) as its version, so
# of two web processes that both found no row the earlier start and its owner win
# under FINAL. Every later write is above it: the server's ns clock while start + now
# exceeds the base (any start after mid-2025), or one above the row it read (a session
# brief's summary fill).
_FIRST_BEGIN_VERSION_BASE = 3_500_000_000_000_000_000
# The idle close writes this far (1 s in ns) above the row the sweep read. That stands
# over any chain of session brief fills and agents' reports since, each one version above
# the row it read (`fill_summary_from_brief`, `_add_report`), and stays below a begin or a
# client's close since, which takes the clock: the sweep picks only rows last written more
# than `run_idle_close_seconds` (at least 1) ago.
_IDLE_CLOSE_VERSION_GAP = 1_000_000_000


def _metadata_json(meta: dict[str, Any]) -> str:
    meta = meta or {}
    text = _dumps(_shortened(meta))
    if len(text) <= _METADATA_LIMIT:
        return text
    kept = {"_truncated": True, "_bytes": len(text), **_kept_when_cut(meta)}
    return _dumps(_shortened(kept))


def _shortened(meta: dict[str, Any]) -> dict[str, Any]:
    """`meta` with the last entries of its key lists dropped, a list at a time, until its
    text fits the limit: the keys that misled go last."""
    over = len(_dumps(meta)) - _METADATA_LIMIT
    for name in (RECALLED, LIKELY_USED, MISLED):
        keys = meta.get(name)
        if over <= 0 or not isinstance(keys, list):
            continue
        kept = list(keys)
        while kept and over > 0:
            over -= len(_dumps(kept.pop())) + bool(kept)  # and its comma
        meta = {**meta, name: kept}
    return meta


def _key_list(meta: dict[str, Any], name: str) -> list[str]:
    """The keys the metadata list `name` holds. A build that did not reserve the name
    stored a client's value as sent, so one that is no list holds none."""
    keys = meta.get(name)
    return [str(k) for k in keys] if isinstance(keys, list) else []


def _reported_lists(meta: dict[str, Any]) -> dict[str, list[str]]:
    """The two lists of `meta` a report writes, those that hold a key."""
    return {name: keys for name in (MISLED, LIKELY_USED) if (keys := _key_list(meta, name))}


def _kept_when_cut(meta: dict[str, Any]) -> dict[str, Any]:
    """The keys a cut metadata keeps: `implicit` and `subject`, by which a session's run
    is found and closed, `closed_by`, by which a run the server closed takes its client's
    close, `closes` when it holds a count, which the run's page reads, `retain` when it
    holds a mode, the one a close applied and a row a deferred
    extraction inserts under the run later takes, `session_run` in its session-run form, which
    ties a run to the reads of the session it was opened in, `begun_over_mcp`, by which an
    agent's `run.complete` closes it or not, the keys its client reported as misleading and as
    likely used, a coding plugin's off-the-record mark (`off_record`, `off_record_spans`), by which
    run.list never folds the run, and what the plugin says of its own recall: the labels, how
    often it stayed silent and why (`recall_gate`), and the `subagents` it started, null when it
    does not know. Every other key goes, `role` and `recalled_keys` included, which the server
    also reads from the row."""
    kept: dict[str, Any] = {k: meta[k] for k in ("implicit", "subject", CLOSED_BY) if k in meta}
    if closes := _client_closes(meta):
        kept[CLOSES] = closes
    # A begin stores the client's own `retain`, of any size: only a mode is kept.
    if meta.get(RETAIN) in run_retention.RETAIN_MODES:
        kept[RETAIN] = meta[RETAIN]
    if session_run := session_run_of(meta):
        kept[SESSION_RUN] = session_run
    if isinstance(meta.get(BEGUN_OVER_MCP), bool):
        kept[BEGUN_OVER_MCP] = meta[BEGUN_OVER_MCP]
    kept.update(_reported_lists(meta))
    # The mark only in the shapes the plugin sends.
    if meta.get("off_record") is True:
        kept["off_record"] = True
    spans = meta.get("off_record_spans")
    if _whole(spans, 1000):
        kept["off_record_spans"] = spans
    for label, word in _RECALL_LABELS.items():
        if said := word(meta.get(label)):
            kept[label] = said
    if isinstance(gate := meta.get("recall_gate"), dict):
        stamps = {k: gate[k] for k in ("v", "since") if _whole(gate.get(k), 2**53)}
        kept["recall_gate"] = stamps | {"silent": turn_labels.silent_counts(gate)}
    if "subagents" in meta and (meta["subagents"] is None or _whole(meta["subagents"], 100_000)):
        kept["subagents"] = meta["subagents"]
    return kept


def _whole(value: Any, most: int) -> bool:
    """A whole number from 0 to `most`; a bool is none."""
    return type(value) is int and 0 <= value <= most


def _client_closes(meta: dict[str, Any]) -> int:
    """How many times the run's client closed it, as `closes` stores it: 2 or more, else 0
    (one close, or none, is not stored)."""
    closes = meta.get(CLOSES)
    return closes if type(closes) is int and closes >= 2 else 0


def _begin_metadata(input: RunBeginInput, prior: RunLedgerRow) -> dict[str, Any]:
    """The metadata a begin stores: the client's, with its role, the session run, who began
    the run (`BEGUN_OVER_MCP`), which a begin sent again never changes, and the keys the run's
    row holds as reported. A key only the server writes is dropped from the client's:
    `session_run` is the run of the MCP session the call came in, else the one the run's row
    already names (a begin re-sent outside the session keeps it). Store-write counts are a
    close's (`run_privacy`): a begin's are dropped."""
    metadata = {
        k: v for k, v in input.metadata.items() if k not in _SERVER_KEYS and k != STORE_WRITES
    }
    if input.role.strip():
        metadata["role"] = input.role.strip().lower()
    stored = _parse_metadata(prior.get("metadata"))
    session_run = current_session_run() or session_run_of(stored)
    if session_run:
        metadata[SESSION_RUN] = session_run
    if _hook_began(prior):
        metadata[BEGUN_OVER_MCP] = False
    elif stored.get(BEGUN_OVER_MCP) is True or (
        call_transport() == "mcp" and input.environment in PLUGIN_HOOK_CLIENTS
    ):
        metadata[BEGUN_OVER_MCP] = True
    return metadata | _reported_lists(stored)


def _dumps(value: Any) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def _parse_metadata(raw: Any) -> dict[str, Any]:
    try:
        v = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def _claim_session(input: RunBeginInput) -> str:
    """The session a run-id claim is held under: the one named, or the sentinel."""
    return input.session_id if names_session(input.session_id) else SENTINEL


def _grade_columns(existing: RunLedgerRow | None) -> RunLedgerRow:
    """The grade columns of an existing run row, or their defaults."""
    e = existing or {}
    return {
        "grade": str(e.get("grade") or ""),
        "grade_source": str(e.get("grade_source") or ""),
        "grade_reason": str(e.get("grade_reason") or ""),
        "grade_ref": str(e.get("grade_ref") or ""),
        "graded_at": e.get("graded_at"),
    }


async def _cut_begin(input: RunBeginInput, prior: RunLedgerRow) -> None:
    """Take out of `input`, in place, what its texts repeat of the caller's private notes:
    the run's row and its audit row are the team's to read. While the notes cannot be read
    the texts sent are left out whole, and of the metadata what a cut one keeps
    (`_kept_when_cut`) stays: a run is worth its row without them. A run begun again then
    keeps the texts, requirements and metadata of its row `prior`."""
    texts = (input.goal, input.user_request, input.expected_outcome, input.metadata)
    try:
        cut = await private_echo.unechoed(input.org, input.namespace, texts)
    except private_echo.PrivateNotesUnread:
        goal, request, expected = (
            str(prior.get(name) or "") for name in ("goal", "user_request", "expected_outcome")
        )
        held = _parse_metadata(prior.get("metadata"))
        held.pop(RETAIN, None)  # of the close this begin opens the run again from
        cut = goal, request, expected, held | _kept_when_cut(input.metadata)
        if stored_requirements(prior.get("requirements")):
            input.requirements = []
    if cut is not texts:
        input.goal, input.user_request, input.expected_outcome, input.metadata = cut


# What a close sends that the run's row, its reflection or its audit row stores as text.
_CLOSE_TEXTS = ("final_response", "summary", "reflection", "metadata", "recalled_keys")


async def _cut_close(
    input: RunCompleteInput, existing: RunLedgerRow, person: str | None = None
) -> None:
    """`_cut_begin` for a close, and again for every text the run's row `existing` holds,
    which may be older than the note; of its metadata what a cut one keeps stays. The notes
    are `person`'s, by default the caller's. Raises while they cannot be read: nothing of
    the close is written yet, and its client sends it again, or the next sweep takes the
    run."""
    metadata = _parse_metadata(existing.get("metadata"))
    held = (
        str(existing.get("goal") or ""),
        str(existing.get("user_request") or ""),
        str(existing.get("expected_outcome") or ""),
        str(existing.get("final_response") or ""),
        stored_requirements(existing.get("requirements")),
        _parse_metadata(existing.get("summary")),
        metadata,
    )
    texts = (tuple(getattr(input, name) for name in _CLOSE_TEXTS), held)
    cut = await private_echo.unechoed(input.org, input.namespace, texts, person)
    if cut is texts:
        return
    for name, sent in zip(_CLOSE_TEXTS, cut[0], strict=True):
        setattr(input, name, sent)
    goal, request, expected, response, requirements, summary, kept = cut[1]
    existing["goal"], existing["user_request"] = goal, request
    existing["expected_outcome"], existing["final_response"] = expected, response
    existing["requirements"] = requirements_json(requirements)
    existing["summary"] = summary_json(summary, from_brief=FROM_BRIEF in summary)
    existing["metadata"] = _dumps(kept | _kept_when_cut(metadata))


async def _begin_texts(input: RunBeginInput, prior: RunLedgerRow) -> RunLedgerRow:
    """The summary and requirements a begin writes: the summary the run's row holds, and
    the requirements sent, their texts masked, else the stored ones (a begin that sends
    none clears none)."""
    requirements = str(prior.get("requirements") or "[]")
    if input.requirements:
        texts = await run_text.masked_texts(
            input.org, input.namespace, [(r.text, REQUIREMENT_CHARS) for r in input.requirements]
        )
        requirements = requirements_json(
            {"id": r.id, "text": text} for r, text in zip(input.requirements, texts, strict=True)
        )
    # The summary carries its line; a begin clears the final response it also covers.
    summary = str(prior.get("summary") or "")
    line = per_item.stored_line(prior) if summary else NO_LINE
    return {
        "summary": summary,
        "requirements": requirements,
        "item_set_id": line.item_set_id,
        "kept_person": line.kept_person,
    }


async def _close_summary(input: RunCompleteInput, existing: RunLedgerRow) -> str:
    """The summary a close writes: the one sent, its texts masked and a dropped item so
    emptied left out, else the one the run's row holds (a session brief saved under the
    run may have filled it)."""
    if input.summary is None:
        return str(existing.get("summary") or "")
    done, *dropped = await run_text.masked_texts(
        input.org,
        input.namespace,
        [(input.summary.done, DONE_CHARS), *((d, DROPPED_CHARS) for d in input.summary.dropped)],
    )
    return summary_json({"done": done, "dropped": [d for d in dropped if d]})


def _repeated_requirement(requirements: Sequence[Requirement]) -> str:
    """The first requirement id given twice, or ''."""
    seen: set[str] = set()
    for requirement in requirements:
        if requirement.id in seen:
            return requirement.id
        seen.add(requirement.id)
    return ""


def _row_to_model(r: RunLedgerRow) -> RunRow:
    metadata = _parse_metadata(r.get("metadata"))
    misled, likely_used = _key_list(metadata, MISLED), _key_list(metadata, LIKELY_USED)
    return RunRow(
        run_id=str(r.get("run_id") or ""),
        agent=str(r.get("agent") or ""),
        user_id=str(r.get("user_id") or "-"),
        session_id=str(r.get("session_id") or "-"),
        goal=str(r.get("goal") or ""),
        user_request=str(r.get("user_request") or ""),
        expected_outcome=str(r.get("expected_outcome") or ""),
        environment=str(r.get("environment") or ""),
        model=str(r.get("model") or ""),
        consumer=str(r.get("consumer") or ""),
        status=r.get("status") or "active",
        started_at=iso_utc_ms(r.get("started_at")),
        completed_at=iso_utc_ms(r.get("completed_at")),
        duration_ms=int(r.get("duration_ms") or 0),
        final_response=str(r.get("final_response") or ""),
        confidence=float(r.get("confidence") or 0.0),
        grade=str(r.get("grade") or ""),
        grade_source=str(r.get("grade_source") or ""),
        grade_reason=str(r.get("grade_reason") or ""),
        grade_ref=str(r.get("grade_ref") or ""),
        graded_at=iso_utc_ms(r.get("graded_at")),
        memories_used=[str(k) for k in (r.get("memories_used") or [])],
        used_versions=_versions_text(r),
        misled=misled,
        likely_used=likely_used,
        memories_written=[str(k) for k in (r.get("memories_written") or [])],
        metadata={k: v for k, v in metadata.items() if k not in (MISLED, LIKELY_USED)},
        budget_usd=float(r.get("budget_usd") or 0.0),
        budget_seconds=int(r.get("budget_seconds") or 0),
    )


def _stored_keys(runs: Iterable[RunRow], lists: Sequence[str]) -> set[str]:
    """Every key, stripped, that the lists `lists` of `runs` name."""
    return {k.strip() for run in runs for name in lists for k in getattr(run, name) if k.strip()}


def _keep_served(run: RunRow, served: AbstractSet[str], lists: Sequence[str]) -> None:
    """Leave in the lists `lists` of `run` only the keys of `served`, those
    `_served_recalled` serves, in place: a key names no row, so it is served only to a
    caller whose labels hide no row of the namespace, while every row stored at it is one
    the caller reads. A key left out answers as one the list never held. With
    `memories_used` among `lists`, `used_versions` keeps the version beside each of its keys
    kept, and none when none of those names one, as a report of the kept keys alone stores
    them (`_kept_versions`)."""
    if "memories_used" in lists and run.used_versions:
        pairs = zip(run.memories_used, run.used_versions, strict=True)
        kept = [version for key, version in pairs if key.strip() in served]
        run.used_versions = kept if any(version != "0" for version in kept) else []
    for name in lists:
        setattr(run, name, [k for k in getattr(run, name) if k.strip() in served])


def _served_lists(shown: AbstractSet[str] | None) -> tuple[str, ...]:
    """The lists of `_STORED_LISTS` a run.list reply with the fields `shown` serves (None:
    every field), `memories_used` also for `used_versions`, which follows its keys."""
    if shown is None:
        return _STORED_LISTS
    asked = shown | ({"memories_used"} if "used_versions" in shown else set())
    return tuple(name for name in _STORED_LISTS if name in asked)


def _folds_lists(input: RunListInput) -> bool:
    """Whether run.list `input`'s filter or order reads a run's stored key lists in the
    statement that pages the runs: its memory-activity fold or a relied-on order."""
    return input.memory_activity != "" or input.order_by in runs_store.UNSERVED_ORDERS


def _judges_served_key(input: RunListInput) -> bool:
    """Whether run.list `input`'s `served_key` names a memory key or a document, whose
    judgment reads rows the Postgres authority commits, so it waits for them
    (`_stored_keys_published`) before the item is judged (`_runs_served`). A skill's rows
    are ClickHouse's alone: its judgment waits for nothing."""
    return bool(input.served_key) and input.served_kind != SKILL


def _judged_left(op: str) -> float:
    """Seconds left of `op`'s judged latency budget (`budgets.judged_budget_ms`, which
    adds back the gates' waits the budget does not price), at least `_STORED_KEYS_MIN_S`."""
    budget = judged_budget_ms(op, OP_BUDGETS_P99_MS[op]) / 1000
    return max(_STORED_KEYS_MIN_S, budget - request_work.age_s())


async def _stored_keys_published(
    op: str, org: str, namespaces: Sequence[str], held: AsyncExitStack
) -> tuple[bool, label_scope.LabelScope | None]:
    """Whether the one wait for Postgres of a request of `op` that serves the keys a run's
    row or its receipts store passed, and the scope it waited under (None without the
    Postgres authority, where nothing waits): under the Postgres authority, until ClickHouse
    holds every revision committed in `namespaces` and their shadows that the caller's label
    scope admits (`published_reads`, with the scope `pg_validation.caller_scope` loads,
    entered on `held`, which the request holds until its keys are judged, so no read after
    it waits again, and those reads run sequentially where the wait says so). run.list waits
    when its fold, its order or its fields read a run's stored key lists, or its
    `served_key` is judged after the wait (`_judges_served_key`); run.reliance for every run
    it finds and every request id. It runs as private work, within what is left of the op's
    judged budget (`_judged_left`), for every such request, whatever the caller's labels or
    the keys stored: the barrier's part of the wait is capped short of that
    (`_STORED_KEYS_WAIT_RESERVE_S`), and the deadline is the backstop, for the barrier's
    read and for the part over the names the scope reads in part (`admit_readable`), which
    moves its end on by the time of its own reads. When it fails, with Postgres down or its
    pool busy too, or runs past that, `degraded` names `stored_keys_unread`: run.list's fold
    then reads every run's lists as empty, its served key lists no run and its page serves
    none of the lists, and run.reliance lists no memory item, document, skill or reported
    key."""
    every = [name for namespace in namespaces for name in (namespace, shadow_of(namespace))]
    scope = await pg_validation.caller_scope(org, every)
    left = _judged_left(op)
    cap = left - _STORED_KEYS_WAIT_RESERVE_S
    try:
        with private_work(logs_after=True), op_named():
            async with asyncio.timeout(left):
                await held.enter_async_context(
                    pg_validation.published_reads(org, every, cap_s=cap, scope=scope)
                )
    except (TimeoutError, *pg_validation.UNPUBLISHED_ERRORS) as e:
        degradations.partial(op, "stored_keys_unread", e)
        return False, scope
    return True, scope


def _judged_as_waited(
    judged: Sequence[str], published: bool, waited: label_scope.LabelScope | None
) -> list[str]:
    """Of `judged` (`_keys_judged_in`), the namespaces whose stored keys are judged after
    the request's wait for Postgres (`_stored_keys_published`): none once it failed, and
    under the Postgres authority only those whose every row the scope it waited under
    keeps too (`label_scope.keeps_every_row`). That scope is loaded once over every
    namespace the request names, apart from each namespace's own, and the two can differ,
    as when the removals' read fails for one load or an entry lapses between them; a
    namespace it may leave rows of out was waited for only for the revisions it admits,
    so a tombstone it skipped would leave a row live that a judgment under a scope
    keeping every row reads as live."""
    if not published:
        return []
    if waited is None:
        return list(judged)
    return [n for n in judged if label_scope.keeps_every_row(waited, n)]


async def _keys_served(
    op: str, org: str, keys: Mapping[tuple[str, str], Collection[str]]
) -> dict[tuple[str, str], set[str]] | None:
    """Of the distinct stored keys `keys` names of each (kind, namespace), those the caller
    is served there (`_JUDGES`), judged after the request's wait for Postgres
    (`_stored_keys_published`) within what is left of the op's judged budget
    (`_judged_left`); None when they answer unread, and `degraded` names
    `stored_keys_unread`: for more than `STORED_KEYS_JUDGED_MAX` keys in all, which are
    not judged, when the judgment runs past the deadline, and when a memory key read
    answers more rows than its keys' ceiling (`search_types.KeyRowsPastCeiling`). Each
    kind of each namespace is judged in one read, side by side, `_JUDGED_AT_ONCE` at a
    time, under the one deadline. A key is never served unjudged. A failure of any read
    fails the op. A caller of a namespace where its labels may hide a row is handed none
    of its memory keys (`_keys_judged_in`), so neither the bound nor the ceiling applies
    to them."""
    if sum(len(named) for named in keys.values()) > STORED_KEYS_JUDGED_MAX:
        degradations.partial(op, "stored_keys_unread", "past the bound of keys")
        return None
    left = _judged_left(op)
    try:
        async with asyncio.timeout(left):
            with statement_timeout(left), stops_when_cut():
                judged = await bounded_gather(
                    _JUDGED_AT_ONCE,
                    [_JUDGES[kind](org, n, named) for (kind, n), named in keys.items()],
                )
                return dict(zip(keys, judged, strict=True))
    except (TimeoutError, KeyRowsPastCeiling) as e:
        degradations.partial(op, "stored_keys_unread", e)
        return None


async def _keys_judged_in(org: str, namespaces: Sequence[str]) -> list[str]:
    """Of `namespaces`, those where the caller may be served a stored key: its label scope
    hides no row of the namespace and its shadow (`label_scope.keeps_every_row`). Elsewhere a
    stored key answers as one never stored, and none is judged. The scope of each is taken
    on the request, before any deadline."""
    scopes = [await label_scope.scope(org, [namespace]) for namespace in namespaces]
    return [
        n
        for n, label in zip(namespaces, scopes, strict=True)
        if label_scope.keeps_every_row(label, n)
    ]


async def _page_served(input: RunListInput, keys: Collection[str], published: bool) -> set[str]:
    """Of `keys`, the distinct keys a page of run.list's rows store in the lists its fields
    serve, those the caller is served (`_keys_served`). It serves none when the request's
    wait for Postgres failed (not `published`, noted there) or the judgment answers them
    unread: the page still answers. A caller whose labels may hide a row is served none,
    and the judgment, handed no key, reads none."""
    judged = await _keys_judged_in(input.org, [input.namespace])
    if not judged or not published:
        return set()
    served = await _keys_served("run.list", input.org, {(MEMORY, input.namespace): keys})
    return set() if served is None else served[(MEMORY, input.namespace)]


async def _runs_served(input: RunListInput, published: bool) -> tuple[list[str], bool, bool]:
    """The ids of the runs whose receipts name run.list `input`'s served item, last served
    first, whether the list is cut (`runs_store.runs_served`), and whether the item was
    not judged.

    A receipt names the item a run read under the namespace the read named, and what is
    stored there may be hidden from the caller, labelled at the read or since, so the item
    is judged first, in the judgment run.reliance gives the items its receipts name
    (`_keys_served`): a memory key by run.get's rule, and none where the caller's labels
    may hide a row (`_keys_judged_in`); a document or a skill by the rule a read of it
    takes. An item the caller is not served lists no run and no cut, as one no run read
    does. One not judged lists none either, and its coverage says the item's access was
    not checked: after a failed wait for Postgres (a memory key's or a document's,
    `_judges_served_key`), when the judgment answers unread, and for a memory key where
    the caller's labels may hide a row. That follows the wait, the time and the scope,
    never the item. Only an item served has its receipts read, as private work: whether
    that read runs follows the judgment, which follows rows hidden from the caller, so it
    counts in neither the request's statements nor its `Server-Timing`."""
    kind, key, ns = input.served_kind, input.served_key, input.namespace
    # The label scope first, on the request, whatever the kind.
    judged_in = bool(await _keys_judged_in(input.org, [ns]))
    served = await _item_served("run.list", input.org, ns, kind, key, published, judged_in)
    if served is None:
        return [], False, True
    if not served:
        return [], False, False
    with private_work(logs_after=True), op_named():
        runs, cut = await runs_store.runs_served(get_client(), input.org, ns, kind, key)
    return runs, cut, False


async def _item_served(
    op: str, org: str, ns: str, kind: str, key: str, published: bool, judged_in: bool
) -> bool | None:
    """Whether the caller of `op` is served the item of `kind` at `key` in `ns`
    (`_keys_served`), the request's wait for Postgres having `published` or not, and the
    caller's labels hiding no row of `ns` (`judged_in`, `_keys_judged_in`) or not; None when
    it is not judged: a memory key or a document after a failed wait, a memory key while
    the caller's labels may hide a row, and a judgment that answers unread."""
    if (kind != SKILL and not published) or (kind == MEMORY and not judged_in):
        return None
    served = await _keys_served(op, org, {(kind, ns): {key}})
    return None if served is None else key in served[(kind, ns)]


async def served_item(op: str, org: str, namespace: str, kind: str, key: str) -> bool:
    """Whether the caller of `op` is served the one item of `kind` (`memory`, `document` or
    `skill`) at `key` in `namespace`, by the judgment run.list gives its `served_key`
    (`_item_served`), after one wait for Postgres for a memory key or a document
    (`_stored_keys_published`), held until the item is judged. A receipt names an item
    whoever read it, and what is stored there may be hidden from the caller, so an op that
    answers from an item's receipts judges the item here first. An item not judged is not
    served, and `degraded` names `stored_keys_unread`: after a failed wait, which names it
    whatever the caller's labels; for a memory key while the caller's labels may hide a
    row of the namespace, a note that follows the scope alone, never the key; and when the
    judgment answers unread. A failure of a read fails the op."""
    async with AsyncExitStack() as held:
        published = True
        if kind != SKILL:
            published, _ = await _stored_keys_published(op, org, [namespace], held)
        # The label scope after the wait, whatever the kind.
        judged_in = bool(await _keys_judged_in(org, [namespace]))
        if published and kind == MEMORY and not judged_in:
            degradations.partial(op, "stored_keys_unread", "labels may hide a row")
        served = await _item_served(op, org, namespace, kind, key, published, judged_in)
        return served is True


async def _stored_keys_unserved(input: RunListInput, published: bool) -> bool:
    """Whether the caller of run.list `input` is served no key a run's row stores, by the
    part of `_served_recalled`'s rule that holds for every key of the namespace alike
    (`key_holders.names_served`): its labels may hide a row of the namespace, a live label
    set of the shadow is one they do not read, or the shadow holds a memory row of a set
    no longer stored. The answer follows the scope, the shadow's live sets and whether
    such a row exists, never a stored key nor which rows are stored at one. While the
    request's wait for Postgres failed (not `published`, noted in `degraded` as
    `stored_keys_unread`), it is served none. A failure of a read fails the op. It is
    taken only for a request whose filter or order reads the lists (`_folds_lists`)."""
    if not _folds_lists(input):
        return False
    if not published:
        return True
    return not await key_holders.names_served(input.org, input.namespace)


def _report(r: RunLedgerRow) -> list[Reported]:
    """The report the run row `r` stores: its keys, each with the version named for it."""
    return reported_entries(r.get("memories_used") or [], r.get("used_versions") or [])


def _versions_text(r: RunLedgerRow) -> list[str]:
    """The versions of the stored report as decimal text, one for each key; empty when
    the report names none."""
    versions = [entry.version for entry in _report(r)]
    return [str(version) for version in versions] if any(versions) else []


def _merge_recalled(existing: Any, incoming: Any, cap: int = 500) -> list[str]:
    """Distinct, order-preserving union of two recalled-key lists."""
    out: list[str] = []
    seen: set[str] = set()
    for src in (existing, incoming):
        for k in src or []:
            key = str(k or "").strip()
            if key and key not in seen:
                seen.add(key)
                out.append(key)
            if len(out) >= cap:
                return out
    return out


async def _recalled(
    ch: Any, org: str, ns: str, run: RunLedgerRow, *, also: Collection[str] | None = None
) -> tuple[list[str] | None, set[str]]:
    """The keys memory.search returned under `run` of which the caller is served a hit
    (`_served_hits`), at most `DERIVED_LIMIT`, None when the trace log is off (absence
    of telemetry is not zero recalls); and those of `also`, the keys the run's row stores
    (run.get's: its recalled keys and its report's), served, each judged as a hit that
    names no row, with the first page of the trace's hits, or alone when the log is off,
    empty or not, as an empty list and one of hidden keys must cost the same. With no
    `also` (run.complete's) and the log off, nothing is judged. The log is read a page at
    a time in key order, each page judged before the cut (`key_holders.run_keys_served`),
    so a key left out takes no place in it, and from `_TRACE_CLOCK_MARGIN` before the
    run's start: a search labelled with the run's id earlier than that, before its
    `run.begin`, is not counted."""
    if not settings.search_trace_log_enabled:
        return None, set() if also is None else await _served_recalled(org, ns, also)
    started = run.get("started_at")
    served = await key_holders.run_keys_served(
        org,
        ns,
        str(run["run_id"]),
        runs_store.DERIVED_LIMIT,
        since=to_naive_utc(started) - _TRACE_CLOCK_MARGIN if started else None,
        judge=partial(_served_hits, org, ns),
        also=also or (),
        ch=ch,
    )
    return served.keys, served.also


def _recalled_count(recalled: list[str] | None) -> int:
    """`recalled` as an answer counts it: -1 for None (the trace log is off, or a client's
    close found the wait for Postgres failed)."""
    return -1 if recalled is None else len(recalled)


async def _served_recalled(org: str, namespace: str, keys: Collection[str]) -> set[str]:
    """Of recalled `keys`, stripped, those the caller is served, each judged as a hit
    that names no row (`_served_hits`): none to a caller whose labels may hide a row of the
    namespace or its shadow, whichever rows are stored at the key; to any other caller, a
    key while it reads every row stored there (`key_holders.trace_hits_read`)."""
    asked = {TraceHit(k.strip()) for k in keys if k.strip()}
    return {h.memory_key for h in await _served_hits(org, namespace, asked)}


async def _served_hits(org: str, namespace: str, hits: Collection[TraceHit]) -> set[TraceHit]:
    """Of recalled `hits`, those the caller is served: a hit whose row the caller's label
    scope reads now, or, for one the trace names no row for, only to a caller whose labels
    hide no row of the namespace (`key_holders.trace_hits_read`), and a per-item decision's
    key (`decision_schema.is_item_key`) only while the namespace holds a live row at it the
    caller reads as well (its `live_only`), since such a decision is in the namespace's
    mirror, served only to the people its item's list admits. A trace row lists every key
    its search served, whoever searched, a client's list what its session was served, and
    a label may have lapsed since. One judgment of every hit; no hit: the label scope and
    the wait for Postgres alone."""
    items = [h.memory_key for h in hits if is_item_key(h.memory_key)]
    return await key_holders.trace_hits_read(org, namespace, hits, live_only=items)


async def _documents_read(org: str, namespace: str, uris: Collection[str]) -> set[str]:
    """Of `uris`, the documents of `namespace` a read of one serves the caller, by the rule
    of a read of its passages at a past time (`past_time.passages_as_served`): each with a
    head, a deleted one included, that the request's label scope admits under the
    namespace or a derived shadow it reads (`source_claims.served_heads`), at an address
    the read of the namespace does not withhold under that scope (`copy_freshness.served`),
    such as a copy of an assigned source nobody verified within the bound. A document whose
    newest row the label condition leaves out answers as missing, and so does one no row
    holds now: nothing tells whether the rows removed were labelled. The bound is applied
    after the heads, to the documents served alone, so its reads and the `degraded` notes
    of a withhold state that cannot be read follow no document hidden from the caller.
    Each step judges an address alone, so the order changes no answer. The bound fails
    closed: an address whose withhold state cannot be read is left out. No head is noted
    (`audit_label.unnoted`): a receipt names a document and the answer serves none of its
    rows, so the request's ledger row keeps its arguments, as for a memory item or a skill.
    Private work: which reads run, and what they read, follow the addresses named and the
    rows hidden."""
    with private_work(logs_after=True), op_named(), audit_label.unnoted():
        heads = await source_claims.served_heads(org, namespace, sorted(uris), own_write=False)
        scope = await label_scope.scope(org, [namespace])
        return set(await copy_freshness.served(org, namespace, list(heads), scope=scope))


async def _skills_read(org: str, namespace: str, names: Collection[str]) -> set[str]:
    """Of `names`, the skills of `namespace` a read of one finds for the caller, by the
    rule of a read of its revisions (`skills.stored_names`). Private work, as
    `_documents_read`."""
    from server.identity.app import skills  # it imports this module

    with private_work(logs_after=True), op_named():
        return await skills.stored_names(org, namespace, names)


# How a stored key of each kind is judged for the caller (`_keys_served`): a memory key by
# run.get's rule, a document's address and a skill's name by the rule a read of one takes.
_JUDGES: Final[Mapping[str, Callable[[str, str, Collection[str]], Awaitable[set[str]]]]] = {
    MEMORY: _served_recalled,
    DOCUMENT: _documents_read,
    SKILL: _skills_read,
}


def _run_in_scope(run: RunLedgerRow) -> bool:
    """Whether the caller's read scope covers `run` (the whole namespace with no
    auth bound). A scope that does not resolve covers no run."""
    try:
        scope = request_scope()
    except (AuthInsufficientError, IdentityIncompleteError):
        return False
    return row_in_read_scope(scope, run.get("user_id"), run.get("session_id"))


def _owned_by(row: RunLedgerRow, user: str) -> bool:
    """`row` (a run, or the claim on its id) is this begin's user's, inside the
    caller's scope: a begin re-opens only its own user's run, whoever calls."""
    return str(row.get("user_id") or "-") == user and _run_in_scope(row)


async def _target_run(
    ch: Any, input: RunBeginInput, run_id: str, claim: runs_store.RunClaim | runs_store.NoClaim
) -> tuple[str, RunLedgerRow | None]:
    """`run_id` and its row when the caller may (re)open it, else the caller's own id
    for it (`_own_run_id`). `claim` is this begin's claim on `run_id`, made before
    this is called."""
    # Sequential: it must see the synchronous insert of a begin that has
    # already dropped its claim.
    with sequential_reads():
        existing = await runs_store.fetch_run(ch, input.org, input.namespace, run_id)
    if isinstance(claim, runs_store.RunClaim) and not claim.won:
        holder: RunLedgerRow = {"user_id": claim.user_id, "session_id": claim.session_id}
        held_by_caller = not claim.unreadable and _owned_by(holder, _user_of(input))
        if not held_by_caller and not (
            existing is not None and _owned_by(existing, _user_of(input))
        ):
            # Another user's claim, or one we cannot read, and no run of the caller's
            # under this id: a retry of the caller's own run keeps it (that holder
            # will read this row and go to its own id).
            return await _own_run(ch, input, run_id)
    if existing is not None and not _owned_by(existing, _user_of(input)):
        # Another user's run: start the caller's own run instead of taking that one over.
        return await _own_run(ch, input, run_id)
    if existing is None:
        # A begin that went to the caller's own id (no claim then) and lost its answer
        # is re-sent: it re-opens that run, whether or not a claim can be made now.
        # The server cannot tell a first begin from that retry, so every first begin
        # with a supplied id pays this one point read.
        own_id, own_row = await _own_run(ch, input, run_id)
        if own_row is not None:
            return own_id, own_row
        if claim is runs_store.NoClaim.UNAVAILABLE and request_narrowed():
            # Nothing atomic keeps another user's concurrent first begin off this id,
            # so a narrowed caller opens a new id only under its own server-made id.
            return own_id, None
    return run_id, existing


def _own_run_id(input: RunBeginInput, requested: str) -> str:
    """The server-made id a caller gets for `requested` when it cannot have that id:
    derived from (org, namespace, user, session, requested), so a retry of a begin
    whose answer was lost lands on the same run, and no other user or session can."""
    seed = json.dumps(
        [input.org, input.namespace, _user_of(input), _claim_session(input), requested]
    )
    return "r" + hashlib.sha256(seed.encode()).hexdigest()[:31]


async def _own_run(
    ch: Any, input: RunBeginInput, requested: str
) -> tuple[str, RunLedgerRow | None]:
    """The caller's own id for `requested`, with its row when a begin already opened it."""
    run_id = _own_run_id(input, requested)
    with sequential_reads():
        existing = await runs_store.fetch_run(ch, input.org, input.namespace, run_id)
    if existing is not None and not _owned_by(existing, _user_of(input)):
        # Another caller named this derived id as its own run_id: a fresh id, so this
        # caller's retries lose their idempotency but never reach that run.
        return uuid.uuid4().hex, None
    return run_id, existing


def _user_of(input: RunBeginInput) -> str:
    return input.user_id or "-"


# ------------------------------------------------------------------- handlers


async def begin_session_run(input: RunBeginInput, *, started_at: datetime) -> None:
    """Open, or re-open, an MCP session's implicit run under the transport's id,
    with no claim (run.begin cannot name that id); a re-opened run keeps its start,
    owner and metadata (an earlier close's `recalled_keys`), less the `closed_by`
    and `retain` of the close it reopens from."""
    ch = get_client()
    with sequential_reads():
        existing = await runs_store.fetch_run(ch, input.org, input.namespace, input.run_id)
    version = None
    if existing is None:
        started_ns = (started_at - datetime(1970, 1, 1)) // timedelta(microseconds=1) * 1000
        version = _FIRST_BEGIN_VERSION_BASE - started_ns
    else:
        metadata = _parse_metadata(existing.get("metadata"))
        metadata.pop(CLOSED_BY, None)
        metadata.pop(RETAIN, None)
        input = input.model_copy(
            update={
                "user_id": str(existing.get("user_id") or input.user_id),
                "session_id": str(existing.get("session_id") or input.session_id),
                "metadata": {**metadata, **input.metadata},
            }
        )
    try:
        record = await _run_record(input, "", opens_anyway=True)
        if record is not None:
            await run_reads.begin(input.org, input.run_id, record.principal, record.ident)
    except Exception as e:  # noqa: BLE001 — the session run opens either way; a read that finds no begin row writes one
        log.warning("begin row of a session run not written: %s", type(e).__name__)
    await _open_run(ch, input, input.run_id, existing, started_at=started_at, version=version)


async def active_session_runs(org: str, run_id: str) -> list[RunLedgerRow]:
    """An MCP session's implicit run, when a web process of the server has begun
    it: oldest first, one per namespace when the subject's tokens default to
    different ones."""
    with sequential_reads():
        return await runs_store.active_runs_by_id(get_client(), org, run_id)


async def run_sessions(org: str, run_id: str) -> list[runs_store.RunSession]:
    """The sessions `run_id` ran in within `org`: one row per namespace it was begun in, at
    most 16, in (namespace, session) order. Unchecked: the caller decides which of their
    namespaces it may read."""
    return await runs_store.run_sessions(get_client(), org, run_id)


async def close_session_run(org: str, run_id: str, *, reason: SessionCloseReason) -> bool:
    """Complete every active row of an implicit session run; False when none is."""
    closed = False
    for row in await active_session_runs(org, run_id):
        closed |= await _complete_session_run(row, reason=reason)
    return closed


async def close_idle_runs(session_idle_seconds: int, client_idle_seconds: int) -> tuple[int, int]:
    """One sweep pass, both legs under one deadline: the implicit session runs
    (`close_idle_session_runs`), then the runs a client opened
    (`close_idle_client_runs`; a window of 0 turns that leg off). Returns how many
    of each closed."""
    deadline = time.monotonic() + IDLE_CLOSE_BUDGET_S
    sessions = await close_idle_session_runs(session_idle_seconds, deadline)
    clients = 0
    if client_idle_seconds > 0:
        clients = await close_idle_client_runs(client_idle_seconds, deadline)
    return sessions, clients


async def close_idle_session_runs(idle_seconds: int, deadline: float | None = None) -> int:
    """Complete the implicit session runs no call of their token reached within
    the idle window; the next pass takes what one pass leaves. Returns how many closed.
    `deadline` is the `time.monotonic()` after which no close starts (default: this
    call's own budget)."""
    if deadline is None:
        deadline = time.monotonic() + IDLE_CLOSE_BUDGET_S
    stale = await runs_store.idle_session_runs(
        get_client(), idle_seconds=idle_seconds, limit=IDLE_CLOSE_BATCH
    )

    async def close(row: RunLedgerRow) -> bool:
        return await _complete_session_run(row, reason="idle", idle_seconds=idle_seconds)

    return await _close_each(stale, close, deadline)


async def close_idle_client_runs(idle_seconds: int, deadline: float | None = None) -> int:
    """Complete the runs a client opened with `run.begin` and never completed, once
    no request has named them within the idle window; the next pass takes what one
    pass leaves. Returns how many closed. `deadline` as in `close_idle_session_runs`."""
    if deadline is None:
        deadline = time.monotonic() + IDLE_CLOSE_BUDGET_S
    picked = await runs_store.idle_client_runs(
        get_client(), idle_seconds=idle_seconds, limit=IDLE_CLOSE_BATCH
    )

    async def close(row: RunLedgerRow) -> bool:
        return await _complete_idle_client_run(row, idle_seconds)

    return await _close_each(picked, close, deadline)


async def _close_each(
    rows: list[RunLedgerRow],
    close_one: Callable[[RunLedgerRow], Awaitable[bool]],
    deadline: float,
) -> int:
    """Close `rows` a few at a time until `deadline`; how many closed. A run of an org that
    is not active on this cell stays open until it is (`org_registry.work_refused`)."""
    slots = asyncio.Semaphore(IDLE_CLOSES_AT_ONCE)
    refused = await org_registry.work_refused()

    async def close(row: RunLedgerRow) -> bool:
        async with slots:
            if time.monotonic() >= deadline:
                return False
            if not org_registry.takes_work(str(row["org"]), refused):
                return False
            try:
                return await close_one(row)
            except Exception as e:  # noqa: BLE001 — one run's close must not hold up the rest
                log.warning("run %s: idle close failed: %s", row["run_id"], e)
                return False

    return sum(await asyncio.gather(*(close(row) for row in rows)))


async def _complete_idle_client_run(picked: RunLedgerRow, idle_seconds: int) -> bool:
    """Complete one client run the sweep picked, while its row is the version the
    sweep read and no request has named it within the idle window. The close judges
    nothing and lasts until the last request the event ledger holds for the run."""
    ch = get_client()
    org, namespace, run_id = str(picked["org"]), str(picked["namespace"]), str(picked["run_id"])
    version = int(picked["version"])
    with sequential_reads():
        existing = await runs_store.fetch_run(ch, org, namespace, run_id, version=version)
    if existing is None or existing.get("status") != "active":
        return False
    started = to_naive_utc(existing["started_at"])
    last = await runs_store.last_request_at(ch, org, run_id, started)
    last = None if last is None else to_naive_utc(last)
    idle_since = _now() - timedelta(seconds=idle_seconds)
    if last is not None and last >= idle_since:
        return False
    close = RunCompleteInput(
        org=org,
        namespace=namespace,
        run_id=run_id,
        status="completed",
        # The sweep cannot say how the run's work went.
        outcome="none",
        retain="keep",
        # At least 1: 0 means "from the start until now".
        duration_ms=max(1, (last - started) // timedelta(milliseconds=1)) if last else 1,
    )
    with sequential_reads():
        state = await run_state.fetch_state(ch, org, namespace, run_id)
    subject = subject_of(str((state or {}).get("actor") or ""))
    await _cut_close(close, existing, await private_echo.person_of(org, subject))
    await _complete(
        ch,
        close,
        existing,
        closed_by="idle",
        # The worker has no request scope: count every write under the run's id.
        scope=WHOLE_NAMESPACE,
        # Under FINAL, whatever the insert order, a begin or a client's close that landed
        # since stands over this close, and this close over the brief fills and agents'
        # reports since.
        version=version + _IDLE_CLOSE_VERSION_GAP,
        idle_since=idle_since,
    )
    return True


async def _complete_session_run(
    row: RunLedgerRow, *, reason: SessionCloseReason, idle_seconds: int | None = None
) -> bool:
    """Complete one row of a session run while it is active (and, for the sweep,
    still idle), judging nothing, so two such closes only repeat the completion. No
    client's close lands on the run: `run.complete` answers its id as a missing run."""
    ch = get_client()
    org, namespace, run_id = str(row["org"]), str(row["namespace"]), str(row["run_id"])
    with sequential_reads():
        existing = await runs_store.fetch_run(ch, org, namespace, run_id)
    if existing is None or existing.get("status") != "active":
        return False
    subject = str(_parse_metadata(existing.get("metadata")).get("subject") or "")
    if idle_seconds is not None and await runs_store.busy_lately(
        ch, org, namespace, run_id, subject, idle_seconds
    ):
        return False
    close = RunCompleteInput(
        org=org,
        namespace=namespace,
        run_id=run_id,
        status="completed",
        # The transport cannot say how the session's work went.
        outcome="none",
        retain="keep",
        # 0: from the run's start, which every web process shares.
        duration_ms=0,
    )
    await _cut_close(close, existing, await private_echo.person_of(org, subject))
    await _complete(
        ch,
        close,
        existing,
        closed_by=f"mcp_{reason}",
        drop_claim=False,  # begin_session_run takes no claim
        # The run id already binds the org, token and session: count every write
        # under it, whoever closes the run.
        scope=WHOLE_NAMESPACE,
    )
    return True


async def handle_run_begin(input: RunBeginInput) -> RunBeginOutput:
    """Open a run. A caller-supplied run_id is claimed (a Keeper key in ClickHouse-only,
    a `loom.run_claims` row under the Postgres authority), then checked against its
    row, then written, then released. A begin that finds the claim held by another user
    goes to a fresh id. A begin that takes the claim after the holder released it reads
    the holder's row, so it goes to a fresh id too: that is why the row read comes after
    the claim. The claim is released only once the row is written; a begin that fails
    first keeps it, so no other user's begin can take the id before a row holds it.
    Without a claim (ClickHouse-only with no Keeper, or Keeper failed) a narrowed caller
    keeps a supplied id only for a run of its own that already exists; a new one gets a
    server-made id. Under the Postgres authority a claim that fails answers 503. A begin
    whose run is recorded writes its begin row first, and goes elsewhere when the id's
    record belongs to another run family (`_recorded_run`); one that step refuses has
    written no run row, so it releases the claim it won."""
    if repeated := _repeated_requirement(input.requirements):
        raise ValidationError(f"requirement ids must be unique: {repeated}")
    _drop_unlisted_recall(input)
    if recalled := _key_list(input.metadata, RECALLED):
        whose = await private_notes.split_keys("run.begin", input.org, input.namespace, recalled)
        if whose.private or whose.unknown:
            # In place: the audit row, which the team reads, is made from this input.
            input.metadata = _recalled_among(input.metadata, set(whose.team))
    ch = get_client()
    supplied = (input.run_id or "").strip()
    parent = input.parent_run.strip()
    _refuse_self_parent(parent, supplied)
    record = await _run_record(input, parent)
    claim: runs_store.RunClaim | runs_store.NoClaim | None = None
    made = named(supplied) is None
    if made:
        # A server-made id cannot collide: nothing to claim or check.
        run_id, existing = uuid.uuid4().hex, None
    elif is_reserved_run_id(supplied):
        # The MCP transport's session runs open only through begin_session_run, the
        # row of a curator pass or of a request for opinions is the server's alone, and a
        # pipeline's run takes no caller's run, which would hold the pipeline's memories.
        run_id, existing = await _own_run(ch, input, supplied)
    else:
        claim = await runs_store.claim_run(
            ch, input.org, input.namespace, supplied, _user_of(input), _claim_session(input)
        )
        run_id, existing = await _target_run(ch, input, supplied, claim)
    won = isinstance(claim, runs_store.RunClaim) and claim.won
    if record is not None:
        note_budget_shape("parent" if record.parent else "recorded")
        try:
            run_id, existing = await _recorded_run(
                ch, input, supplied, run_id, existing, record, made=made
            )
        except Exception:  # raised again: no run row holds the id, so nothing keeps it
            if won:
                await runs_store.delete_claim(ch, input.org, input.namespace, supplied)
            raise
    opened = await _open_run(
        ch, input, run_id, existing, parent_run=record.parent if record is not None else ""
    )
    if won:
        await runs_store.delete_claim(ch, input.org, input.namespace, supplied)
    return opened


@dataclass(frozen=True, slots=True)
class _RunRecord:
    """What a begin records of its run: its writer, the identity of its rows, and the
    run it continues ('' for none), already checked."""

    principal: labels.Principal
    ident: run_reads.Ident
    parent: str


async def _run_record(
    input: RunBeginInput, parent: str, *, opens_anyway: bool = False
) -> _RunRecord | None:
    """The begin row a begin writes, with its checked `parent` ('' for none); None when
    this begin records nothing (`run_reads.recorded_writer`): auth off, a read-only bot
    without a companion, or a fleet where an older build may serve or that cannot be read.
    A bot's begin while an older build serves again answers the fleet gate's refusal, and
    while a fleet once read at the migration cannot be read `run_label_unavailable`,
    unless the run `opens_anyway` (an MCP session's), which then records nothing. A parent
    outside the caller's run family (and not the run of a bot that names the caller's as
    its companion writer), past retention or unknown answers as a run that does not
    exist."""
    from server.auth.context import current_auth

    p = await run_reads.recorded_writer(input.org, current_auth(), refuses=not opens_anyway)
    if p is None:
        return None
    if parent:
        await _check_parent(input.org, parent, p)
    return _RunRecord(p, run_reads.identity(input, p), parent)


async def _recorded_run(
    ch: Any,
    input: RunBeginInput,
    supplied: str,
    run_id: str,
    existing: RunLedgerRow | None,
    record: _RunRecord,
    *,
    made: bool,
) -> tuple[str, RunLedgerRow | None]:
    """Write the begin row, and the parent row, of the run a recorded begin opens, and
    answer that run with its row: `run_id` while no other run family's record holds it.
    A supplied id is claimed per namespace and a run's record kept per org, and a person
    and a bot acting for them share a user, so the id picked can hold another family's
    record, whose reads this run's would never join. The begin then goes to the caller's
    own id for `supplied`, and from there, or when another family's begin of the same id
    is the earliest begin row read back, to a fresh server-made id. The parent row waits
    for that read-back (`run_reads.link_parent`); a server-made id (`made`) holds no
    record, so it takes both rows in one insert. A link to the run the begin opens, or one
    that would make the run's chain too long (`_check_chain`), answers 422 before anything
    is written, and a row not stored `run_label_unavailable`; neither opens a run."""
    org, p, ident = input.org, record.principal, record.ident
    if not made and await _of_another_family(org, run_id, p):
        run_id, existing = await _own_run(ch, input, supplied)
        if await _of_another_family(org, run_id, p):
            run_id, existing, made = uuid.uuid4().hex, None, True
    if record.parent:
        # The id the begin opens, which can be the caller's own id for the one it supplied.
        # A fresh id taken below continues no run yet, so the check holds for it too.
        _refuse_self_parent(record.parent, run_id)
        await _check_chain(org, run_id, record)
    if not made:
        await _stored(p, run_reads.begin(org, run_id, p, ident))
        if not await _of_another_family(org, run_id, p, fresh=True):
            if record.parent:
                await _stored(p, run_reads.link_parent(org, run_id, record.parent, p, ident))
            return run_id, existing
        # Another family's begin of the same id is the earlier one
        # (`server.memory.store.run_reads` says how far that order is the storage order).
        run_id, existing = uuid.uuid4().hex, None
    await _stored(p, run_reads.begin(org, run_id, p, ident, parent=record.parent))
    return run_id, existing


def _refuse_self_parent(parent: str, run_id: str) -> None:
    if parent and parent == run_id:
        raise ValidationError("a run cannot continue itself", reason="parent_is_self")


async def _stored(p: labels.Principal, write: Awaitable[None]) -> None:
    """Await a write of the run's record; one not stored refuses the begin."""
    try:
        await write
    except run_reads.RunReadsUnavailable as e:
        run_reads.refuse(p, "store_unavailable", e)


async def _of_another_family(
    org: str, run_id: str, p: labels.Principal, *, fresh: bool = False
) -> bool:
    """Whether the run's record names a run family other than `p`'s as its owner; `fresh`
    reads past the process's cache."""
    try:
        b = await run_reads.family_of_run(org, run_id, fresh=fresh)
    except run_reads.RunReadsUnavailable as e:
        run_reads.refuse(p, "store_unavailable", e)
    return b is not None and b.family != p.family


async def _check_parent(org: str, parent: str, p: labels.Principal) -> None:
    from server.tasks.app.run_resolve import NO_RUN  # run_resolve imports this module

    try:
        b = await run_reads.family_of_run(org, parent)
        oldest = _now() - timedelta(days=int(settings.run_reads_retention_days))
        if b is None or to_naive_utc(b.began_at) < oldest:
            raise NotFoundError(NO_RUN, run_id=parent)
        if b.family != p.family and not await run_reads.companion_of(org, b.family, p.family):
            raise NotFoundError(NO_RUN, run_id=parent)
    except run_reads.RunReadsUnavailable as e:
        run_reads.refuse(p, "store_unavailable", e)


async def _check_chain(org: str, run_id: str, record: _RunRecord) -> None:
    """Refuse a link that would make the run's chain hold more than `PARENT_CHAIN_MAX`
    runs: the run, the parent's chain and, for a run begun again with another parent, the
    runs it already continues."""
    key, parent = labels.run_key(run_id), labels.run_key(record.parent)
    try:
        chain = await run_reads.chain_of(org, key, parent=parent)
    except run_reads.RunReadsUnavailable as e:
        run_reads.refuse(record.principal, "store_unavailable", e)
    if len(chain) > PARENT_CHAIN_MAX:
        raise ValidationError(
            f"a run's parent chain holds at most {PARENT_CHAIN_MAX} runs",
            reason="parent_chain_too_long",
        )


async def _open_run(
    ch: Any,
    input: RunBeginInput,
    run_id: str,
    existing: RunLedgerRow | None,
    *,
    started_at: datetime | None = None,
    version: int | None = None,
    parent_run: str = "",
) -> RunBeginOutput:
    """Write the run's active row and answer with its id. A new row starts at
    `started_at` (default: now); `version` replaces the server's (a session run's first
    begin). `parent_run`: the run it continues, linked by the parent row written before
    (`_recorded_run`), which the answer echoes."""
    prior = existing or {}
    await _cut_begin(input, prior)
    # A re-sent begin that names no session or budget keeps the run's. A cost
    # budget belongs to its session, so it is kept only while the session is.
    if _hook_began(prior):
        # The plugin still ends this run: an agent's begin keeps the environment that says so.
        input = input.model_copy(update={"environment": prior["environment"]})
    prior_session = str(prior.get("session_id") or SENTINEL)
    session_id = input.session_id if names_session(input.session_id) else prior_session
    prior_usd = float(prior.get("budget_usd") or 0.0)
    kept_usd = prior_usd if session_id == prior_session else 0.0
    budget_usd = input.budget_usd or kept_usd
    dropped_usd = prior_usd > 0 and budget_usd == 0
    budget_seconds = input.budget_seconds or int(prior.get("budget_seconds") or 0)
    # The begin row in the ledger carries the run it opened, so begin and complete join
    # on `run_id` (the body names none; the transport's fallback is the header run, empty
    # for a bare client).
    set_ledger_run(run_id)
    started = started_at or _now()
    if existing is not None and existing.get("started_at"):
        # Same run_id re-sent (hook retry, tracing id reuse): a replace that
        # keeps the original start so duration stays honest.
        started = existing["started_at"]
    row: RunLedgerRow = {
        "org": input.org,
        "namespace": input.namespace,
        "agent": input.agent,
        "user_id": input.user_id or "-",
        "session_id": session_id,
        "run_id": run_id,
        "goal": input.goal,
        "user_request": input.user_request,
        "expected_outcome": input.expected_outcome,
        "environment": input.environment,
        "model": input.model,
        "consumer": input.consumer,
        "status": "active",
        "started_at": started,
        "completed_at": None,
        "duration_ms": 0,
        "final_response": "",
        "confidence": 0.0,
        # A re-sent begin keeps what the run reported, whose credit stands, and its grade.
        "memories_used": prior.get("memories_used") or [],
        "used_versions": prior.get("used_versions") or [],
        "memories_written": [],
        **_grade_columns(existing),
        "metadata": _metadata_json(_begin_metadata(input, prior)),
        "budget_usd": budget_usd,
        "budget_seconds": budget_seconds,
        **await _begin_texts(input, prior),
    }
    if version is not None:
        row["version"] = version
    from server.tasks.app import run_progress  # run_progress imports this module

    await asyncio.gather(
        runs_store.insert_runs(ch, [row]), run_progress.write_begin_state(ch, input, row, existing)
    )
    next_step = (
        f"run_id={run_id}. Pass it as run_id on writes (memory.set, memory.update, "
        "observe.record) so the run's writes and observations join this ledger. A body run_id on "
        "memory.search or memory.ask filters to the run's own rows; over HTTP, label "
        "reads with the X-Loom-Run-Id header instead. Over MCP, reads are labelled "
        "with the session's own run, not this one. When done, call run.complete "
        "with the memory_keys you actually relied on in memories_used."
    )
    if dropped_usd:
        next_step += (
            " The run moved to another session, so its budget_usd was dropped;"
            f" re-send budget_usd with session_id={session_id} to set one."
        )
    return RunBeginOutput(
        run_id=run_id,
        status="active",
        started_at=iso_utc_ms(started),
        next=next_step,
        parent_run=parent_run,
    )


@dataclass(frozen=True, slots=True)
class _UsageCredit:
    """What crediting a report did: the memories it credited and the events written
    (`counts`), the version the report named for each used one (`_kept_versions`), and how
    many it named that no prompt held."""

    counts: run_feedback.ReportCounts = field(default_factory=run_feedback.ReportCounts)
    used_versions: list[int] = field(default_factory=list)
    undelivered: int = 0


def _kept_versions(input: RunCompleteInput, kept: list[str]) -> list[int]:
    """The version the request named for each key of `kept`, the keys a close stores: 0
    for a key it named none for, and no list when no kept key has one. A version stays
    with its key whatever the close dropped around it: the request's two lists are
    read as pairs, by the stripped key, and a key sent twice keeps its first version."""
    named: dict[str, int] = {}
    if input.used_versions:
        for key, version in zip(input.memories_used, input.used_versions, strict=True):
            named.setdefault(key.strip(), int(version))
    versions = [named.get(key, 0) for key in kept]
    return versions if any(versions) else []


async def _credit_used(
    ch: Any,
    input: RunCompleteInput,
    existing: RunLedgerRow,
    outcome: run_feedback.Outcome,
    *,
    room: int,
) -> _UsageCredit:
    """Label the memories the report names (`run_feedback.record_report`), what a failed
    run used and what misled it charged, never what it merely recalled.
    With `memories_delivered`, a used key the client never put in front of the model earns
    nothing: the agent cannot have relied on it. One the run's row holds as used or
    misleading still goes through: it earns nothing more, but may have been judged since.
    At most `room` more used keys that resolve are credited: the run's row holds no more
    than one report may name."""
    used = list(dict.fromkeys(k.strip() for k in input.memories_used if k and k.strip()))
    stored = _parse_metadata(existing.get("metadata"))
    used_before = set(existing.get("memories_used") or [])
    misled_before = set(_key_list(stored, MISLED))
    undelivered = 0
    if input.memories_delivered is not None:
        delivered = {k.strip() for k in input.memories_delivered if k and k.strip()}
        reportable = delivered | used_before | misled_before
        kept = [k for k in used if k in reportable]
        undelivered, used = len(used) - len(kept), kept
    if not (used or input.memories_misled or input.memories_likely_used):
        return _UsageCredit(undelivered=undelivered)
    # Only rows inside the caller's read scope take credit: a token bounded to one
    # user never moves another user's counters. A scope that does not resolve
    # credits nothing (the close itself still lands).
    try:
        scope = request_scope()
    except (AuthInsufficientError, IdentityIncompleteError):
        return _UsageCredit(undelivered=undelivered)
    counts = await run_feedback.record_report(
        run_feedback.ReportRun(
            org=input.org,
            namespace=input.namespace,
            run_id=input.run_id,
            agent=str(existing.get("agent") or ""),
            outcome=outcome,
            weight=int(input.weight),
            scope=scope,
            used_keys=used_before,
            misled_keys=misled_before,
            likely_keys=set(_key_list(stored, LIKELY_USED)),
        ),
        used=used,
        misled=input.memories_misled,
        likely_used=input.memories_likely_used,
        room=room,
        ch=ch,
    )
    return _UsageCredit(
        counts=counts,
        used_versions=_kept_versions(input, counts.used_keys),
        undelivered=undelivered,
    )


def _drop_unlisted_recall(input: RunBeginInput | RunCompleteInput) -> None:
    """Drop the metadata's recalled keys that are no list, in place: no read takes a key from
    them, and their text, which the team would read, can name a private note."""
    if not isinstance(input.metadata.get(RECALLED, []), list):
        input.metadata = {k: v for k, v in input.metadata.items() if k != RECALLED}


def _recalled_among(metadata: dict[str, Any], keys: AbstractSet[str]) -> dict[str, Any]:
    """A client's `metadata` whose recalled keys are only those among `keys`."""
    if RECALLED not in metadata:
        return metadata
    return {**metadata, RECALLED: [k for k in _key_list(metadata, RECALLED) if k.strip() in keys]}


def _named_keys(input: RunCompleteInput) -> list[str]:
    """Every memory key the report names, in whichever field."""
    lists = [
        *(getattr(input, name) for name in _KEY_FIELDS),
        input.memories_delivered or [],
        _key_list(input.metadata, RECALLED),
        input.reflection.evidence if input.reflection else [],
    ]
    return [key for keys in lists for key in keys]


def _naming(input: RunCompleteInput, among: AbstractSet[str]) -> dict[str, Any]:
    """The fields of `input` that name memories, each with only its keys in `among`."""

    def kept(keys: list[str]) -> list[str]:
        return [k for k in keys if k.strip() in among]

    fields: dict[str, Any] = {name: kept(getattr(input, name)) for name in _KEY_FIELDS}
    fields["metadata"] = _recalled_among(input.metadata, among)
    if input.used_versions:
        named = zip(input.memories_used, input.used_versions, strict=True)
        fields["used_versions"] = [v for k, v in named if k.strip() in among]
    if input.memories_delivered is not None:
        fields["memories_delivered"] = kept(input.memories_delivered)
    if input.reflection is not None:
        fields["reflection"] = input.reflection.model_copy(
            update={"evidence": kept(input.reflection.evidence)}
        )
    return fields


async def _credit_private(
    ch: Any, input: RunCompleteInput, existing: RunLedgerRow, out: RunCompleteOutput
) -> None:
    """Label the caller's private notes `input`, their part of a report, names. The labels go
    to their home, `input`'s namespace, under the run, so the run's row says nothing of them
    and only `out`, which the caller reads, counts them. `degraded` says
    `private_notes_unread` when this part of the report was cut, for the caller to send
    again, and `private_labels_pending` when this process still holds the labels and sends
    them itself: a report sent again before they land counts the notes twice. With both, the
    labels still held may be the notes' or only the team's, so the report is not to be sent
    again: a note may miss its credit, and none counts twice."""
    credit = await private_notes.beside(
        "run.complete",
        partial(
            _credit_used,
            ch,
            input,
            RunLedgerRow(agent=existing.get("agent") or ""),
            _outcome(input, existing),
            room=MEMORIES_USED_MAX,
        ),
        None,
        seconds=_PRIVATE_WRITE_S,
    )
    counts = credit.counts if credit else run_feedback.ReportCounts()
    labelled = counts.used_keys or counts.misled_keys or counts.likely_keys
    # The labels alone say what the run reported of a note: a report sent again and
    # `run.get` find them only once they landed. A cut report may have recorded some, which
    # the wait cannot tell from the team's.
    if (labelled or credit is None) and not await run_feedback.labels_landed("run.complete"):
        degradations.partial("run.complete", "private_labels_pending")
    if counts.used:
        out._team_part = out.model_copy()
        out.private_used = counts.used


def _hook_began(run: RunLedgerRow) -> bool:
    """Whether a coding plugin's hook began `run`, and so ends it with the session."""
    if run.get("environment") not in PLUGIN_HOOK_CLIENTS:
        return False
    metadata = _parse_metadata(run.get("metadata"))
    # A row begun once by its hook, or by an earlier build, has no `begun_over_mcp`: a
    # session run then says that its agent began it.
    return not metadata.get(BEGUN_OVER_MCP, session_run_of(metadata))


def _is_report(run: RunLedgerRow) -> bool:
    """Whether a `run.complete` on `run` is an agent's report, which closes nothing: one
    that named no run and was given the one its connection claims, whoever began that run,
    or one over MCP on a run a coding plugin's hook began."""
    return claim_stamped() or (call_transport() == "mcp" and _hook_began(run))


async def handle_run_complete(input: RunCompleteInput) -> RunCompleteOutput:
    ch = get_client()
    existing: RunLedgerRow | None = None
    # An id the server reserves, named or taken from the connection's claim, is not read,
    # so it answers the same whether or not a row holds it: the server alone closes an MCP
    # session's run, which reports nothing, and a row of the curator's worker, and no one
    # closes a pipeline's run.
    if not is_reserved_run_id(input.run_id):
        # Complete follows begin by a few hundred milliseconds, and the point read may
        # land on a replica that has not seen the begin's part yet (observed: NOT_FOUND
        # 0.2-3.6 s after a begin that existed). Sequential consistency makes the read
        # see the synchronous insert that preceded it.
        with sequential_reads():
            existing = await runs_store.fetch_run(
                ch, input.org, input.namespace, input.run_id, versioned=True
            )
    # Another user's run and a reserved id answer like a missing run.
    if existing is None or not _run_in_scope(existing):
        raise NotFoundError(
            f"run {input.run_id!r} not found in {input.org}/{input.namespace}; "
            "call run.begin first",
            run_id=input.run_id,
        )
    # After the run was found in the caller's scope: the refusal says nothing to a
    # caller that scope would refuse. Before any write.
    if input.used_versions and len(input.used_versions) != len(input.memories_used):
        raise ValidationError(
            f"used_versions has {len(input.used_versions)} entries for "
            f"{len(input.memories_used)} memories_used: send one version for each key, "
            "0 for unknown"
        )
    # A run an earlier build began under `*` may end there, but a lesson is a new memory.
    if input.namespace == "*" and input.reflection is not None and not input.reflection.is_empty():
        raise ValidationError(WILDCARD_REFUSED)
    from server.tasks.app import run_progress  # run_progress imports this module

    # The run's row, its reflection and its credit are the team's to read: they name the
    # team's memories, and no key that may be a person's private note or a per-item
    # decision of the team's mirror.
    _drop_unlisted_recall(input)
    whose = await private_notes.split_keys(
        "run.complete", input.org, input.namespace, _named_keys(input)
    )
    own = None
    if whose.private:
        # Before `input` loses these keys.
        fields = _naming(input, set(whose.private))
        own = input.model_copy(update=fields | {"namespace": whose.home})
    if whose.private or whose.unknown:
        # In place: the audit row, which the team reads too, is made from this input.
        for name, keys in _naming(input, set(whose.team)).items():
            setattr(input, name, keys)
    await _cut_close(input, existing)
    report = _is_report(existing)
    ctx = partial(_close_ctx, input)
    # Before any write: a line that cannot be settled closes nothing. A report stores no
    # text, so it keeps the row's line; its checks store theirs. One read of the write's
    # reads settles both.
    with one_call():
        line = None if report else await _close_line(input, existing, ctx)
        checks_line = await run_progress.checks_line(ctx, input.checks)
    # Before any write: the count of the run's recalled keys the caller is served reads
    # the trace log and judges its keys, and a read that fails closes nothing, so a retry
    # never counts the run's usage twice.
    try:
        recalled, _ = await _recalled(ch, input.org, input.namespace, existing)
    except pg_validation.UNPUBLISHED_ERRORS:
        # The wait for Postgres failed. A session's end sends its close once, so the close
        # is stored as the log being off would store it, counting no recalled key (-1):
        # nothing it writes follows the count, and the wait comes before any page is read,
        # so the answer follows the lag alone, never the keys hidden from the caller.
        recalled = None
    # Before the close and its credit: a close the run's limit of checks refuses, or whose
    # checks or links fail to land, closes nothing, so a retry never counts the run's
    # usage twice.
    recorded = await run_progress.record_close_checks(ch, existing, input.checks, checks_line)
    linked = await run_progress.record_close_links(ch, existing, input.commits, input.pr_number)
    if report:
        out = await _add_report(ch, input, existing, recalled=_recalled_count(recalled))
    else:
        existing.pop("version", None)  # a close takes the clock's
        out = await _complete(ch, input, existing, line=line, recalled=_recalled_count(recalled))
    out = out.model_copy(update=per_item.line_answer(line, checks_line))
    out.checks_recorded = recorded
    out.commits_recorded = linked
    if own is not None:
        await _credit_private(ch, own, existing, out)
    return out


async def _close_line(
    input: RunCompleteInput, existing: RunLedgerRow, ctx: Callable[[], WriteContext]
) -> Line | None:
    """The line a client's close stores `final_response` and `summary` with
    (`per_item.text_line` over `ctx()`), None when it writes neither: the row keeps its
    line. A first close replaces the final response, empty or not; a later one only with
    one it sends. A summary is replaced when one is sent."""
    written: dict[str, bool] = {}
    if input.final_response or not _closed_by_client(existing):
        written["final_response"] = bool(input.final_response)
    if input.summary is not None:
        written["summary"] = bool(input.summary.done or input.summary.dropped)
    return await per_item.text_line(
        ctx,
        existing,
        written,
        left=any(existing.get(f) for f in per_item.RUN_TEXT if f not in written),
    )


def _close_ctx(input: RunCompleteInput) -> WriteContext:
    """The context of the close's lines (`labels.line_label`)."""
    return WriteContext.current(
        input.org,
        input.namespace,
        "run.complete",
        user_id=input.user_id,
        requested=input.per_item_outcome,
    )


def _used_columns(existing: RunLedgerRow, credit: _UsageCredit) -> RunLedgerRow:
    """The memories the run's row then holds as used, with their versions: those it holds,
    then those this report credited; no versions when neither named one."""
    held = [str(k) for k in existing.get("memories_used") or []]
    held_versions = [int(v) for v in existing.get("used_versions") or []]
    new, versions = credit.counts.used_keys, credit.used_versions
    if held_versions or versions:
        versions = (held_versions or [0] * len(held)) + (versions or [0] * len(new))
    return {"memories_used": held + new, "used_versions": versions}


async def _reported_metadata(meta: dict[str, Any], counts: run_feedback.ReportCounts) -> str:
    """The run's metadata `meta` as its row stores it, with the keys the report added
    (`record_report`). Only its label says that a key the limit cut was reported, so the
    row then waits for the labels, and a report sent again counts none of those keys twice.
    Best effort: labels that do not land in time do not stop the close."""
    for name, keys in ((MISLED, counts.misled_keys), (LIKELY_USED, counts.likely_keys)):
        if keys:
            meta[name] = _key_list(meta, name) + keys
    text = _metadata_json(meta)
    if _reported_lists(_parse_metadata(text)) != _reported_lists(meta):
        await run_feedback.labels_landed("run.complete")
    return text


def _closed_by_client(row: RunLedgerRow) -> bool:
    """Whether `row` is closed by a close its client sent: one the server made names
    itself in `closed_by`. An older build stored a client's `closed_by` as sent, so the
    value may be no text."""
    closer = _parse_metadata(row.get("metadata")).get(CLOSED_BY)
    return row.get("status") != "active" and not (
        isinstance(closer, str) and closer in SERVER_CLOSES
    )


_OUTCOME_OF: dict[str, run_feedback.Outcome] = {
    "completed": "positive",
    "failed": "negative",
    "cancelled": "none",
}


def _outcome(input: RunCompleteInput, existing: RunLedgerRow) -> run_feedback.Outcome:
    """How the call says the run ended. One after the client's own close does not judge the
    run, the first one did: what it adds is credited with no outcome."""
    if _closed_by_client(existing):
        return "none"
    return input.outcome or _OUTCOME_OF[input.status]


async def _take_report(
    ch: Any,
    input: RunCompleteInput,
    existing: RunLedgerRow,
    *,
    status: RunStatus,
    now: datetime,
    scope: ReadFilters | None = None,
    recalled: int = -1,
) -> tuple[_UsageCredit, RunCompleteOutput]:
    """What every `run.complete` does with its report: credits the memories no earlier one
    named, records a run of each procedure among those used and writes the reflection.
    Answers with the credit and with the call's answer, `status` the run's. `scope` bounds
    what counts as written (default: the request's read scope); `recalled` is the count of
    the run's recalled keys the caller is served, which a client's close takes before any
    write, and a server's close does not take (-1)."""
    outcome = _outcome(input, existing)
    later = _closed_by_client(existing)
    duration_ms = int(input.duration_ms or 0)
    started = existing.get("started_at")
    if duration_ms <= 0 and isinstance(started, datetime):
        duration_ms = max(0, int((now - started.replace(tzinfo=None)).total_seconds() * 1000))
    # Before the credit: a count that fails fails the close with nothing credited, so a
    # retry never counts the run's usage twice.
    if scope is None:
        scope = request_scope()
    written = await runs_store.written_keys(
        ch, input.org, input.namespace, input.run_id, scope=scope
    )
    observations = await runs_store.observation_count(
        ch, input.org, input.namespace, input.run_id, scope=scope
    )
    room = MEMORIES_USED_MAX - len(existing.get("memories_used") or [])
    credit = await _credit_used(ch, input, existing, outcome, room=room)
    counts = credit.counts

    # A procedure the agent relied on is a procedure the agent ran: the same report that
    # credits the row also lands one row in its run ledger, so procedure.evolve (and the
    # scheduled evolve worker) has evidence without a second call the agent never makes.
    # The path is left empty: loom knows the run happened and how it ended, not which
    # steps were visited, and never guesses. `none` outcomes write nothing. Best effort;
    # never fails the close.
    procedure_runs_recorded = 0
    if outcome != "none":
        procedural = [r for r in counts.id_rows if str(r.get("memory_type") or "") == "procedural"]
        procedure_runs_recorded = await _record_procedure_runs(
            input, existing, procedural, ok=outcome == "positive", duration_ms=duration_ms
        )
    reflection_key = ""
    if input.reflection is not None and not input.reflection.is_empty():
        # Tagged with the status the run keeps, a later close's own status left out.
        said = {"status": status} if later else {}
        reflection_key = await _write_reflection(existing, input.model_copy(update=said))

    from server.memory.app.recall_credit import note_closer_from_request

    note_closer_from_request(input.org)  # this consumer closes the usage loop
    return credit, RunCompleteOutput(
        run_id=input.run_id,
        status=status,
        duration_ms=duration_ms,
        already_closed=later,
        used_applied=counts.used,
        undelivered=credit.undelivered,
        evidence_applied=counts.evidence,
        harm_applied=counts.harm,
        misled_applied=counts.misled,
        likely_used_applied=counts.likely_used,
        memories_written=written,
        recalled=recalled,
        observations=observations,
        reflection_key=reflection_key,
        procedure_runs_recorded=procedure_runs_recorded,
    )


async def _add_report(
    ch: Any, input: RunCompleteInput, existing: RunLedgerRow, *, recalled: int
) -> RunCompleteOutput:
    """Take an agent's report on a run it does not end (`_is_report`): what it names is
    credited and joins the run's row, whose every other column stays, the texts and the
    `retain` sent with the report left out. The row is written one version above the one
    read, never at the clock, so a close that landed meanwhile stands."""
    credit, out = await _take_report(
        ch, input, existing, status=existing["status"], now=_now(), recalled=recalled
    )
    counts = credit.counts
    if counts.used_keys or counts.misled_keys or counts.likely_keys:
        metadata = await _reported_metadata(_parse_metadata(existing.get("metadata")), counts)
        row = RunLedgerRow(**existing)
        row.update(_used_columns(existing, credit))
        row.update({"metadata": metadata, "version": existing["version"] + 1})
        await runs_store.insert_runs(ch, [row])
    return out


async def _complete(
    ch: Any,
    input: RunCompleteInput,
    existing: RunLedgerRow,
    *,
    drop_claim: bool = True,
    scope: ReadFilters | None = None,
    version: int | None = None,
    idle_since: datetime | None = None,
    closed_by: str = "",
    line: Line | None = None,
    recalled: int = -1,
) -> RunCompleteOutput:
    """Close the run from its stored row `existing`; the caller checked access.
    `closed_by` names a close the server makes (`CLOSED_BY`), "" a client's. A close after
    the client's own keeps that close's account of how the run ended (its status,
    confidence and session label) and the credit of the memories it reported: it credits
    only the memories no close of the run reported yet, adds its own checks, retain,
    metadata, summary and response, and ends the run at its own time, as a coding plugin's
    session-end close does after the agent's.
    `scope` bounds what it counts as written (default: the request's read scope);
    `version` replaces the server's as the closed row's version; `idle_since`, the idle
    close's, is the start of the idle window it judged the run in, and a live-state row
    written since stays open (`write_close_state`); `line`, a client's close's, the line
    its texts are stored with (None keeps the row's, as a server close does); `recalled`,
    a client's close's, the count of the run's recalled keys it is served (`_take_report`;
    a server's close counts none)."""
    now = _now()
    started = existing.get("started_at")
    later = _closed_by_client(existing)
    status = existing["status"] if later else input.status

    # Before the credit: a blacklist check that fails refuses the close before any usage
    # event is written, so a retry never counts the run's usage twice.
    summary = await _close_summary(input, existing)
    credit, out = await _take_report(
        ch, input, existing, status=status, now=now, scope=scope, recalled=recalled
    )

    # The client said how the run ended: that label belongs to the session too, where the
    # contrast pass pairs on it and where it outranks anything a judge would later read
    # into the summary. Best effort; `none` says nothing and writes nothing.
    outcome = _outcome(input, existing)
    session_id = str(existing.get("session_id") or SENTINEL)
    if outcome in ("positive", "negative") and names_session(session_id):
        await _label_session(ch, existing, input, outcome, session_id)

    meta = _parse_metadata(existing.get("metadata"))
    # The mode the client's last close applied: applied again, a demotion would compound.
    # A server close applied `keep`, so its client's close applies its own or the default.
    applied = str(meta.get(RETAIN) or "") if later else ""
    retain_mode, retention = await _retain_run_rows(ch, input, now, applied=applied)

    _close_metadata(meta, input, closed_by=closed_by, retain_mode=retain_mode, later=later)
    row = RunLedgerRow(**existing)
    row.update(
        {
            "status": status,
            "started_at": started if isinstance(started, datetime) else now,
            "completed_at": now,
            "duration_ms": out.duration_ms,
            "final_response": input.final_response
            or (str(existing.get("final_response") or "") if later else ""),
            "confidence": float(existing.get("confidence") or 0)
            if later
            else float(input.confidence),
            "memories_written": out.memories_written,
            "metadata": await _reported_metadata(meta, credit.counts),
            "summary": summary,
        }
    )
    row.update(_used_columns(existing, credit))
    if version is not None:
        row["version"] = version
    if line is not None:
        row["item_set_id"], row["kept_person"] = line.item_set_id, line.kept_person
    from server.tasks.app import run_progress  # run_progress imports this module

    await asyncio.gather(
        runs_store.insert_runs(ch, [row]),
        run_progress.write_close_state(ch, existing, status, idle_since=idle_since),
    )
    if drop_claim:  # run.begin already dropped its claim; this drops one a begin left behind
        await runs_store.delete_claim(ch, input.org, input.namespace, input.run_id)
    out.retain = retain_mode
    out.retained = retention.retained
    out.demoted = retention.demoted
    out.expiring = retention.expiring
    return out


def _close_metadata(
    meta: dict[str, Any],
    input: RunCompleteInput,
    *,
    closed_by: str,
    retain_mode: str,
    later: bool,
) -> None:
    """Add the close's metadata to the run's stored `meta`. `later`: the client closed
    the run before, so this close is counted in `closes`."""
    # `closed_by` names who wrote the close it sits on: a close that replaces that one
    # carries its own or none. The others are the server's: `session_run`, written at the
    # begin, `closes`, which counts the client's closes, and the reported keys
    # (`_reported_metadata`).
    meta.pop(CLOSED_BY, None)
    before = _client_closes(meta) or 1
    meta.pop(CLOSES, None)
    meta.update({k: v for k, v in input.metadata.items() if k not in _SERVER_KEYS})
    if closed_by:
        meta[CLOSED_BY] = closed_by
    if later:
        meta[CLOSES] = before + 1
    stamp_store_writes(meta, input.metadata, input.org)
    # The mode this close applied, over a caller's own key: a row written under the run
    # after the close takes it (`closed_retain`).
    meta[RETAIN] = retain_mode
    if input.recalled_keys:
        # What the session's tools served, kept beside the run for run.get's `recalled`;
        # never a usage event.
        meta[RECALLED] = _merge_recalled(meta.get(RECALLED), input.recalled_keys)


async def _retain_run_rows(
    ch: Any, input: RunCompleteInput, now: datetime, *, applied: str
) -> tuple[str, run_retention.Counts]:
    """Apply the call's `retain` (else `applied`, the mode an earlier close of the run
    applied, else the server default) to the run's live rows, unless that is `applied`,
    which that close already applied. Fail-open."""
    from server.settings import settings

    mode = input.retain or applied or str(settings.memory_run_complete_retain)
    if mode not in run_retention.RETAIN_MODES:
        mode = "keep"
    if mode == applied:
        return mode, run_retention.Counts()
    return mode, await _retain(
        ch, input.org, input.namespace, input.run_id, mode, now, source_operation="run.complete"
    )


async def _retain(
    ch: Any,
    org: str,
    namespace: str,
    run_id: str,
    mode: str,
    now: datetime,
    *,
    memory_ids: list[str] | None = None,
    source_operation: str,
) -> run_retention.Counts:
    """`run_retention.apply` with the deployment's demote factor, floor and expiry
    grace, on the run's rows or on those of `memory_ids` alone, for the write
    `source_operation` names."""
    from server.settings import settings

    return await run_retention.apply(
        org=org,
        namespace=namespace,
        run_id=run_id,
        mode=mode,
        ch=ch,
        now=now,
        demote_factor=float(settings.memory_expiry_demote_factor),
        demote_floor=float(settings.memory_expiry_demote_floor),
        expire_days=int(settings.memory_run_complete_expire_days),
        memory_ids=memory_ids,
        source_operation=source_operation,
    )


async def closed_retain(org: str, namespace: str, run_id: str) -> str:
    """The mode a row written under `run_id` now takes: `demote` or `expire` when the
    run is closed and its close recorded that mode, else ''. '' for no run id, a run
    that is missing, outside the caller's read scope or still active (its own close
    reads every row it holds), a close with `keep`, and a close that recorded no mode."""
    if named(run_id) is None:
        return ""
    # Sequential: a close another process wrote a moment ago is read.
    with sequential_reads():
        existing = await runs_store.fetch_run(get_client(), org, namespace, run_id)
    if existing is None or existing.get("status") == "active" or not _run_in_scope(existing):
        return ""
    mode = _parse_metadata(existing.get("metadata")).get(RETAIN)
    return str(mode) if mode in run_retention.ACTING_MODES else ""


async def retain_late_rows(
    org: str,
    namespace: str,
    run_id: str,
    mode: str,
    memory_ids: list[str],
    *,
    source_operation: str,
) -> None:
    """Apply `mode`, the one `closed_retain` answered before the rows were written, to
    the rows `memory_ids` written under the closed run since, and to no other row of the
    run: a row the close revised is not revised again. Fail-open, as the close's own
    retention is. `source_operation` is the writer of those rows."""
    # Sequential: the rows and their embeddings rows were written a moment ago.
    with sequential_reads():
        await _retain(
            get_client(),
            org,
            namespace,
            run_id,
            mode,
            _now(),
            memory_ids=memory_ids,
            source_operation=source_operation,
        )


async def _record_procedure_runs(
    input: Any,
    existing: RunLedgerRow,
    rows: list[dict[str, Any]],
    *,
    ok: bool,
    duration_ms: int = 0,
) -> int:
    """One procedure.record_run per procedural memory in memories_used, under
    the procedure row's own identity. Returns how many landed."""
    if not rows:
        return 0
    recorded = 0
    seen: set[str] = set()
    for r in rows:
        key = str(r.get("memory_key") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            await run_feedback.record_procedure_run(
                org=input.org,
                namespace=input.namespace,
                agent=str(r.get("agent") or "-"),
                user_id=str(r.get("user_id") or "-"),
                session_id=str(r.get("session_id") or "-"),
                memory_key=key,
                ok=ok,
                note=f"run.complete {input.run_id} ({input.status})"[:512],
                # The run's wall clock is the one cost a run report knows.
                duration_ms=max(0, int(duration_ms or 0)),
            )
            recorded += 1
        except Exception as e:  # noqa: BLE001 — per-row best effort
            log.warning("run.complete procedure run for %s failed: %s", key, e)
    return recorded


async def _label_session(
    ch: Any, existing: RunLedgerRow, input: RunCompleteInput, outcome: str, session_id: str
) -> None:
    from server.memory.app.session_outcomes import record_outcome

    try:
        await record_outcome(
            ch,
            org=input.org,
            namespace=input.namespace,
            agent=str(existing.get("agent") or "-"),
            user_id=str(existing.get("user_id") or "-"),
            session_id=session_id,
            run_id=input.run_id,
            outcome=outcome,
            confidence=float(input.confidence) if input.confidence > 0 else 1.0,
            reason=f"run.complete status={input.status}",
            source="client",
        )
    except Exception as e:  # noqa: BLE001 — the close must not fail on the label
        log.warning("run.complete: session outcome write failed for %s: %s", input.run_id, e)


_REFLECTION_ITEM_LIMIT = 500


async def _write_reflection(existing: RunLedgerRow, input: RunCompleteInput) -> str:
    """One `reflection` memory per run, through the normal memory.set path
    (blacklist, embedding, provenance, its label) under the run's own identity: a lesson
    drawn from restricted items is kept or labelled as the close's `per_item_outcome`
    asks, as a memory.set is. Excluded from unfiltered recall by
    memory_types.HIDDEN_FROM_UNFILTERED_SEARCH. Best-effort: a failed write, or one its
    label refuses, never fails the close."""
    assert input.reflection is not None
    r = input.reflection

    def _clean(items: list[str]) -> list[str]:
        return [str(x).strip()[:_REFLECTION_ITEM_LIMIT] for x in items if str(x).strip()]

    lists = {
        "what_worked": _clean(r.what_worked),
        "what_failed": _clean(r.what_failed),
        "assumptions": _clean(r.assumptions),
        "lessons": _clean(r.lessons),
        "improvements": _clean(r.improvements),
    }
    if not any(lists.values()):
        return ""  # whitespace-only lists: nothing was learned
    evidence_keys = list(dict.fromkeys(str(k).strip() for k in r.evidence if str(k).strip()))
    value: dict[str, Any] = {
        "run_id": input.run_id,
        "goal": str(existing.get("goal") or ""),
        "status": input.status,
        **lists,
        # A lesson names what it rests on.
        "evidence": evidence_keys,
    }
    # The role the run declared at begin: the reflection is tagged with it so
    # memory.search(role=...) prefers same-role lessons.
    role = str(_parse_metadata(existing.get("metadata")).get("role") or "").strip().lower()
    tags = ["reflection", f"run:{input.run_id}", f"status:{input.status}"]
    if role:
        value["role"] = role
        tags.append(f"role:{role}")
    key = f"reflection:{input.run_id}"
    try:
        await run_feedback.write_reflection(
            org=input.org,
            namespace=input.namespace,
            agent=str(existing.get("agent") or "-"),
            user_id=str(existing.get("user_id") or "-"),
            session_id=str(existing.get("session_id") or "-"),
            run_id=input.run_id,
            memory_key=key,
            value=value,
            tags=tags,
            confidence=float(r.confidence),
            # Unvalidated lessons fade: memory.verify or a positive outcome renews; 0 means
            # no expiry.
            ttl_seconds=int(r.expires_in_days) * 86400 if r.expires_in_days > 0 else None,
            per_item_outcome=input.per_item_outcome,
        )
    except Exception as e:  # noqa: BLE001 — the close must not fail on a lesson
        log.warning("run.complete: reflection write failed for %s: %s", input.run_id, e)
        return ""
    # One `derived_from` edge per evidence key, so the grounding grade and the
    # graph leg see what the lesson rests on. Best-effort per edge.
    if evidence_keys:
        for ek in evidence_keys[:50]:
            try:
                await run_feedback.link_derived_from(
                    org=input.org,
                    namespace=input.namespace,
                    from_key=key,
                    to_key=ek,
                    explanation=f"reflection of run {input.run_id}",
                    confidence=float(r.confidence),
                    run_id=input.run_id,
                )
            except Exception as e:  # noqa: BLE001 — the reflection stands
                log.warning("run.complete: reflection edge %s -> %s failed: %s", key, ek, e)
    return key


# A session-addressed grade covers at most this many runs (a PR is reviewed a handful of
# times; the cap only stops a runaway session).
_GRADE_SESSION_LIMIT = 200


async def _runs_to_grade(ch: Any, input: RunGradeInput) -> list[RunLedgerRow]:
    """The run addressed by `run_id`, or the session's runs, newest first. A row of the
    curator's worker, a pass's or a request's, is never among them: no caller grades
    one, by its id or by its session. An MCP session's run is among them: once closed
    it takes a verdict as any run does."""
    rows = await runs_store.runs_to_grade(
        ch,
        input.org,
        input.namespace,
        run_id=input.run_id,
        session_id=input.session_id,
        limit=1 if input.run_id else _GRADE_SESSION_LIMIT,
    )
    return [r for r in rows if not is_curator_run_id(str(r["run_id"]))]


async def handle_run_grade(input: RunGradeInput) -> RunGradeOutput:
    """Grade closed runs and apply the namespace's rules to proposals those runs used.
    Automatic rejection needs auto mode. A separate publication rule can accept
    eligible team copies in either mode.

    The grade is a new version of each run row carrying every column, so a
    regrade replaces the verdict and the per-memory counts (derived from the
    rows, `proposals.graded_counts`) follow it. Unlike run.complete's outcome
    it writes no usage events: a self-reported `completed` and a graded pass
    are different signals, and folding both into `evidence` would count a run
    twice."""
    if not (input.run_id or input.session_id):
        raise ValidationError("pass exactly one of run_id or session_id")
    ch = get_client()
    rows = await _runs_to_grade(ch, input)
    if not rows:
        what = f"run {input.run_id!r}" if input.run_id else f"session {input.session_id!r}"
        raise NotFoundError(f"{what} has no runs in {input.org}/{input.namespace}")
    source, reason, ref = input.source.strip(), input.reason.strip(), input.ref.strip()
    now = _now()
    to_write: list[RunLedgerRow] = []
    counted: set[str] = set()
    skipped_active = unchanged = 0
    for r in rows:
        if str(r.get("status") or "") == "active":
            skipped_active += 1  # a run is graded after it closed
            continue
        counted.update(str(k) for k in (r.get("memories_used") or []) if k)
        if (r.get("grade"), r.get("grade_source"), r.get("grade_reason"), r.get("grade_ref")) == (
            input.grade,
            source,
            reason,
            ref,
        ):
            unchanged += 1
            continue
        row = RunLedgerRow(**r)
        row.update(
            {
                "grade": input.grade,
                "grade_source": source,
                "grade_reason": reason,
                "grade_ref": ref,
                "graded_at": now,
            }
        )
        to_write.append(row)
    if to_write:
        await runs_store.insert_runs(ch, to_write)
    # Reapply the policy even on an unchanged grade so a newly enabled rule can act.
    keys = sorted(counted)
    label = await _grader_scope(input.org, input.namespace) if keys else None
    decided = await _policy_apart(input.org, input.namespace, keys, ch)
    return RunGradeOutput(
        graded=len(to_write),
        run_ids=[str(r["run_id"]) for r in to_write],
        skipped_active=skipped_active,
        unchanged=unchanged,
        memories_counted=len(counted),
        proposals_decided=_decisions_served(decided, label),
    )


async def _grader_scope(org: str, namespace: str) -> label_scope.LabelScope | None:
    """The caller's label scope over `namespace`, which narrows the answer's decisions
    (`_decisions_served`), read before the rules run and whatever they find: the request's
    memo of it (`namespace_labels.scope_memo`) then answers the rules' own read. So the
    request's statements and whether it is marked unverified do not depend on a hidden
    proposal waiting at a graded key, and the read is the request's own work: its
    statements count in the request's parts, its loader logs, and a scope that rests on a
    grant check that could not be verified marks the request unverified. None when it
    cannot be read, which marks the request unverified too."""
    try:
        return await label_scope.scope(org, [namespace])
    except Exception as e:  # noqa: BLE001 — the grade landed; an unread label scope names no decision
        log.warning("run.grade: label scope of %s unread: %s", namespace, e)
        note_answered_unverified()
        return None


async def _policy_apart(org: str, namespace: str, keys: list[str], ch: Any) -> list[PolicyDecision]:
    """`proposals.apply_policy` over the keys the graded runs used, apart from the grading
    request. The rules decide for the namespace whatever the grader reads, and any writer
    grades, so nothing of their work tells the caller of a row it is not served. They run
    as private work: their statements count in no part of `Server-Timing` or of the
    request's ledger row, and their log lines are dropped. The rows they decide are noted
    for no audit or ledger row of the request (`audit_label.unnoted`); the decisions' own
    audit rows carry their rows' labels (`proposals._audit_decisions`). Their `degraded`
    notes stay off the answer and are logged once the private work ends, and so is a
    failure, caught inside the read `noting_unverified` hears so that a check they could
    not verify before it still marks the request unverified: the grade landed, and the
    next grade applies the rules again."""
    from server.memory.app import proposals as _proposals

    if not keys:
        return []
    failed: list[Exception] = []

    async def rules() -> list[PolicyDecision]:
        try:
            return await _proposals.apply_policy(org, namespace, keys, ch=ch)
        except Exception as e:  # noqa: BLE001 — the grade landed; the policy retries on the next
            failed.append(e)
            return []

    with degradations.scoped() as notes, audit_label.unnoted(), private_work():
        decided, unverified = await noting_unverified(rules())
    for e in failed:
        log.warning("run.grade: proposal policy failed for %s: %s", namespace, e)
    if noted := [n for n in notes if isinstance(n, str)]:
        log.warning("run.grade: proposal policy of %s degraded: %s", namespace, noted)
    if unverified:
        note_answered_unverified()
    return decided


def _decisions_served(
    decided: Sequence[PolicyDecision], label: label_scope.LabelScope | None
) -> list[RunGradeProposal]:
    """The decisions of `decided` whose row the caller's label scope `label` admits
    (`label_scope.admits`, `_grader_scope`): a decision on a row the caller is not served
    is left out, with its key and counts, and every decision when the scope could not be
    read (None). A labelled row the answer names is noted (`audit_label.note`), as a read
    that serves it would note it."""
    if label is None:
        return []
    served = [d for d in decided if label_scope.admits(d.row, label)]
    for d in served:
        audit_label.note(d.row)
    return [
        RunGradeProposal(
            memory_key=d.memory_key,
            decision=d.decision,
            passes=d.counts.passes,
            fails=d.counts.fails,
        )
        for d in served
    ]


async def fill_summary_from_brief(
    org: str, namespace: str, run_id: str, done: Sequence[str], dropped: Sequence[str]
) -> bool:
    """Add what a session brief saved under the run `run_id` added (`done`, `dropped`, each
    item masked as a close's summary is) to the run's summary when the run has none or
    briefs wrote the one it has (`brief_summary`); True when it wrote one. A summary
    `run.complete` sent is kept. Another user's run is left as a missing one is, and a
    run under an id the server reserves (an MCP session's or a curator's row, or a
    pipeline's run) is not read. The row is written one version above the one read, never
    at the clock, so a close that landed meanwhile stands with the summary it wrote or
    kept. The filled summary is stored with the save's line joined to the row's
    (`labels.line_label`), as a close's is: a line that cannot be settled raises its
    refusal before anything is written."""
    if not (any(done) or any(dropped)) or is_reserved_run_id(run_id):
        return False
    ch = get_client()
    with sequential_reads():
        row = await runs_store.fetch_run(ch, org, namespace, run_id, versioned=True)
    if row is None or not _run_in_scope(row):
        return False
    texts = await run_text.masked_texts(
        org, namespace, [*((d, DONE_CHARS) for d in done), *((d, DROPPED_CHARS) for d in dropped)]
    )
    summary = brief_summary(str(row.get("summary") or ""), texts[: len(done)], texts[len(done) :])
    if not summary:
        return False
    # The fill leaves the final response and the items earlier saves filled in place.
    line = await line_label(
        WriteContext.current(org, namespace, "session.brief_save"),
        stored=per_item.stored_line(row),
    )
    filled = RunLedgerRow(**row)
    filled.update(
        {
            "summary": summary,
            "item_set_id": line.item_set_id,
            "kept_person": line.kept_person,
            "version": int(row["version"]) + 1,
        }
    )
    await runs_store.insert_runs(ch, [filled])
    return True


async def run_exists(org: str, namespace: str, run_id: str) -> bool:
    """Whether the namespace holds the run `run.get` would answer for, read without
    serving it."""
    if is_request_run_id(run_id):
        return False  # as `run.get` answers: the row is the curator worker's
    # Sequential: a session run's row may have been written a moment ago.
    with sequential_reads():
        return await runs_store.fetch_run(get_client(), org, namespace, run_id) is not None


# A window retraction spans at most this long, and one call cancels at most this many
# labels (a call that reaches it answers `more`; the next continues, as the cancelled
# ones net to zero). A dry run counts the same first page and answers `more` too.
RETRACT_WINDOW_MAX = timedelta(days=30)
RETRACT_MAX_LABELS = 5000  # not a setting: a page; any size cancels the same labels
# How far past RETRACT_WINDOW_MAX a window may run: `since` 30 days before the caller's
# now, read against the server's own a moment later or on a clock ahead, still passes.
RETRACT_WINDOW_SKEW = timedelta(minutes=1)
# How far before `since` a window's read starts on `ts`. `ts >= ts_from` filters rows: a
# label and its compensations are written at or after the credit, by any replica's
# clock, so a day covers one running behind (a compensation it wrote before the label's
# own time would be missed, and the label cancelled again).
RETRACT_CLOCK_SLACK = timedelta(days=1)
# A run's read starts here: its labels can predate its ledger row (`X-Loom-Run-Id` and
# `memory.outcome_run` name any id, and `run.begin` can take one later).
_EPOCH = to_naive_utc(UNIX_EPOCH)
# The earliest `since`: the read's bounds are DateTime, which starts at the epoch.
RETRACT_SINCE_MIN = _EPOCH + RETRACT_CLOCK_SLACK


async def handle_run_retract_credit(input: RunRetractCreditInput) -> RunRetractCreditOutput:
    """Cancel usage credit already posted, with compensating events (never a delete):
    a run's, or the caller's own labels credited inside a bounded window.

    On a run, a writer cancels the labels its own principal posted and an admin of the
    namespace every principal's; a run outside the caller's read scope answers like a
    missing one. Either also cancels what they reported of their own private notes on the
    run (`_retract_private`). The window form always keeps to the caller's own labels."""
    run_id = named(input.run_id.strip()) or ""
    if bool(run_id) == (input.since is not None):
        raise ValidationError("pass exactly one of run_id or since")
    if input.until is not None and input.since is None:
        raise ValidationError("until bounds a window: pass it with since")
    if run_id:
        done = await _retract_run(input, run_id)
    else:
        done = await _retract_window(input)
    out = RunRetractCreditOutput(
        run_id=run_id,
        used_retracted=done.used,
        evidence_retracted=done.evidence,
        harm_retracted=done.harm,
        misled_retracted=done.misled,
        likely_used_retracted=done.likely_used,
        events_written=done.events_written,
        more=done.more,
        dry_run=input.dry_run,
    )
    if run_id:
        await _retract_private(input, run_id, out)
    return out


async def _caller_actors(org: str) -> list[str]:
    """Every spelling of the caller's principal a label may carry, case-folded as
    `label_actor` stamps it: the token's, and each one the directory ties to it. The
    directory is read under the token's own spelling, as for grants. A directory read
    that fails refuses with a 503: read as the token's spelling alone, the retraction
    would leave the labels under the person's other spelling credited and answer 200."""
    from server.auth.aliases import verified_spellings
    from server.core.principals import PROCESS_PREFIX, actor_for
    from server.memory.app.provenance import label_actor, writer_actor
    from server.memory.domain.trust import fold_principal, subject_of

    actor = writer_actor()
    subject = subject_of(actor)
    if not subject:
        return [label_actor()]
    try:
        # The token's subject first, then each spelling the directory ties to it.
        spellings = await verified_spellings(org, subject)
    except Exception as e:  # a failed read refuses, never narrows the scope
        raise BackendUnavailableError("the caller's spellings could not be read; retry") from e
    sa = actor.startswith(PROCESS_PREFIX)
    return list(
        dict.fromkeys(fold_principal(actor_for(s, is_service_account=sa)) for s in spellings)
    )


async def _retract_run(input: RunRetractCreditInput, run_id: str) -> run_feedback.CreditRetraction:
    """The run's labels: the caller's own, or every principal's for a namespace admin.
    An admin also reaches labels whose run has no ledger row in the namespace (a
    `X-Loom-Run-Id` or a search trace's run names any id); with neither a row nor a
    label, the run answers as missing. So does a run named `ERASED`, which a user erasure
    writes on every label it scrubs that names a run, even one a client named so: an
    admin's call would cancel every such label of the namespace. A request-shaped
    id is read as holding no row: its row is the curator worker's, so a caller who is
    not an admin is answered as for a missing run."""
    from server.auth.authz import row_reach
    from server.erasure.domain.scopes import ERASED
    from server.operations.base import Role

    missing = NotFoundError(
        f"run {run_id!r} not found in {input.org}/{input.namespace}", run_id=run_id
    )
    if run_id == ERASED:
        raise missing
    run = None
    if not is_request_run_id(run_id):
        with sequential_reads():
            run = await runs_store.fetch_run(get_client(), input.org, input.namespace, run_id)
    if run is not None and not _run_in_scope(run):
        raise missing
    # Its answer decides the result (a 404, or the caller's own labels only), so a grant
    # read that failed refuses with a 503: read as "not an admin", it would cancel only
    # an admin's own labels and answer 200.
    admin = await row_reach(input.org, input.namespace, Role.ADMIN)
    if admin is None:
        raise BackendUnavailableError("the caller's grants could not be read; retry")
    if run is None and not admin:
        raise missing
    done = await run_feedback.retract_credit(
        input.org,
        input.namespace,
        run_id=run_id,
        # From the epoch, by the run_id index: a label can predate the run's ledger row.
        ts_from=_EPOCH,
        actors=None if admin else await _caller_actors(input.org),
        dry_run=input.dry_run,
        limit=RETRACT_MAX_LABELS,
    )
    found = any(
        (
            done.used,
            done.evidence,
            done.harm,
            done.misled,
            done.likely_used,
            done.events_written,
            done.more,
        )
    )
    # Read after the retraction landed this process's buffer, so a label just posted counts.
    if (
        run is None
        and not found
        and not await run_feedback.run_has_labels(input.org, input.namespace, run_id)
    ):
        raise missing
    return done


async def _retract_private(
    input: RunRetractCreditInput, run_id: str, out: RunRetractCreditOutput
) -> None:
    """Cancel the caller's own labels on the run in their home, where `_credit_private`
    filed them, and count their notes in `out`, which the caller alone reads."""

    async def retract() -> run_feedback.CreditRetraction | None:
        to = await private_notes.reach(input.org, input.namespace)
        if to is None:
            return None
        return await run_feedback.retract_credit(
            input.org,
            to.home,
            run_id=run_id,
            ts_from=_EPOCH,
            actors=await _caller_actors(input.org),
            dry_run=input.dry_run,
            limit=RETRACT_MAX_LABELS,
        )

    done = await private_notes.beside("run.retract_credit", retract, None, seconds=_PRIVATE_WRITE_S)
    if done is not None and done.memories:
        out._team_part = out.model_copy()
        out.private_retracted = done.memories
        out.more = out.more or done.more


async def _retract_window(input: RunRetractCreditInput) -> run_feedback.CreditRetraction:
    """The caller's own labels credited in [since, until), `until` at most now."""
    now = _now()
    floor = f"since must be on or after {RETRACT_SINCE_MIN.date()}"
    try:
        since = to_naive_utc(input.since)
        until = min(to_naive_utc(input.until) or now, now)
    except OverflowError:  # an offset that takes year 1 or 9999 out of range
        raise ValidationError(f"{floor}, and until before 9999") from None
    if since is None or since >= until:
        raise ValidationError("since must be before until and before now")
    if since < RETRACT_SINCE_MIN:
        raise ValidationError(floor)
    if until - since > RETRACT_WINDOW_MAX + RETRACT_WINDOW_SKEW:
        raise ValidationError(f"the window spans at most {RETRACT_WINDOW_MAX.days} days; split it")
    # A credit time is a whole second, and each bound is bound as one: `since` starts at
    # its second, and an `until` inside a second ends after it (rounded down,
    # `credited_at < until` would miss a label credited earlier in that second).
    since = to_naive_utc_second(since)
    if until.microsecond:
        until = until.replace(microsecond=0) + timedelta(seconds=1)
    return await run_feedback.retract_credit(
        input.org,
        input.namespace,
        since=since,
        until=until,
        ts_from=since - RETRACT_CLOCK_SLACK,
        actors=await _caller_actors(input.org),
        dry_run=input.dry_run,
        limit=RETRACT_MAX_LABELS,
    )


async def handle_run_get(input: RunGetInput) -> RunGetOutput:
    # The row of a request for the curator's opinions is no run a caller reads:
    # `curator.status` reports it. Whether or not a row holds the id, it answers as
    # missing.
    if is_request_run_id(input.run_id):
        return RunGetOutput(found=False)
    # Whether a pass's figures are served is decided by the id's shape and the caller's
    # label state, before the row is read. The read of any other id holds its store
    # figures back where the org may hold a labelled row: its granule can hold a request
    # row, whose metadata the read takes before it drops the row.
    if is_pass_run_id(input.run_id):
        withheld = not await decide_pass_figures(input.org, input.namespace)
    else:
        withheld = False
        await request_work.withhold_store_parts_in(input.org)
    ch = get_client()
    existing = await runs_store.fetch_run(ch, input.org, input.namespace, input.run_id)
    if existing is None:
        return RunGetOutput(found=False)
    from server.tasks.app import run_progress  # run_progress imports this module

    # Its closing texts as the caller reads their line.
    (existing,) = await per_item.lines_as_read(input.org, [existing], per_item.RUN_TEXT)
    run = _row_to_model(existing)
    await hide_store_writes([run], input.org, input.namespace)
    if withheld:
        withhold_pass_figures([run])
    # run.get is refused to narrowed tokens (in neither SCOPED_OPS nor NARROW_SAFE_OPS),
    # so it always reads the whole namespace.
    # The traced keys and the stored ones are judged together, the stored ones kept in
    # the metadata only while the caller is served them, and so are the keys of the
    # report the row stores.
    stored = _key_list(run.metadata, RECALLED)
    also = {k.strip() for k in stored if k.strip()} | _stored_keys([run], _REPORTED_LISTS)
    written, observations, (recalled, served), story, signals = await asyncio.gather(
        runs_store.written_keys(
            ch, input.org, input.namespace, input.run_id, scope=WHOLE_NAMESPACE
        ),
        runs_store.observation_count(
            ch, input.org, input.namespace, input.run_id, scope=WHOLE_NAMESPACE
        ),
        _recalled(ch, input.org, input.namespace, existing, also=also),
        run_progress.run_story(ch, existing, input),
        _private_signals("run.get", input.org, input.namespace, [input.run_id]),
    )
    # A begin and a close leave a private note's key out (`private_notes.split_keys`); a
    # read holds to the caller's labels whatever the row holds. A run whose stored keys
    # are all hidden answers as one that stored none: an empty list would tell of them.
    if kept := [k for k in stored if k.strip() in served]:
        run.metadata[RECALLED] = kept
    else:
        run.metadata.pop(RECALLED, None)
    _keep_served(run, served, _REPORTED_LISTS)
    # The keys the plugin's hooks saw served under this session join the trace-derived
    # set (MCP reads are ledgered under the connection's own run and never reach the
    # trace query above).
    stashed = run.metadata.get(RECALLED) if isinstance(run.metadata, dict) else None
    if stashed:
        recalled = _merge_recalled(recalled, stashed)
    since, until = _run_window(existing)
    # A withheld pass's close is not served, nor the time it took.
    elapsed = 0 if withheld else max(0, int((until - since).total_seconds()))
    turns, unpriced, cost = 0, 0, 0.0
    if names_session(run.session_id):
        turns, unpriced, cost = await runs_store.run_cost(
            ch, input.org, input.namespace, run.session_id, since, until
        )
    # The row's column holds the writes the close counted, none while the run is active,
    # and none written after the close: the live read answers.
    run.memories_written = written
    out = RunGetOutput(
        found=True,
        run=run,
        recalled=_recalled_count(recalled),
        recalled_keys=recalled or [],
        observations=observations,
        turns=turns,
        unpriced_turns=unpriced,
        cost_usd=cost,
        elapsed_seconds=elapsed,
        over_budget=budgets_exceeded(
            budget_usd=run.budget_usd,
            budget_seconds=run.budget_seconds,
            cost_usd=cost,
            elapsed_seconds=elapsed,
        ),
        **story,
    )
    if signals:
        out._team_part = out.model_copy(update={"run": run.model_copy()})
        run.private_signals = signals[input.run_id]
    return out


async def _private_signals(
    op: str, org: str, namespace: str, run_ids: list[str]
) -> dict[str, list[PrivateSignal]]:
    """What the caller reported of their own private notes on each of `run_ids`."""
    read = partial(private_notes.run_signals, org, namespace, run_ids)
    found = await private_notes.beside(op, read, None) or {}
    return {run_id: [PrivateSignal(**s) for s in signals] for run_id, signals in found.items()}


def _run_window(row: RunLedgerRow) -> tuple[datetime, datetime]:
    """When the run was open, on the server's clock: from its start to its close, or to now."""
    return row["started_at"], row.get("completed_at") or _now()


async def handle_run_reliance(input: RunRelianceInput) -> RunRelianceOutput:
    """What the run was served in the namespace and in the others the call names, under
    its own id and, while it was open, under the run of the session it was opened in,
    beside what its last `run.complete` kept as relied on; or what one request served,
    as far as its receipts are the caller's to list (`_request_label`). With
    `include_content`, the text of each revision where its history retains it and what
    each item says now (`run_as_served`). A failed receipt read fails the op: a partial
    answer would print a report as having no record. Nothing is written.

    A memory item the receipts name and a key the run's row stores in its report
    (`memories_used` with their versions, `misled`, `likely_used`) are listed only while
    the caller is served the key by run.get's rule, in the item's namespace, and a
    document or a skill only while a read of it finds it for the caller
    (`_served_receipts`): an item or a key left out answers as one the receipts and the
    report never named, in the items, their cut, `truncated` and `found`. With `keys`,
    only the report's entries and flags of those keys are judged, as only their items are
    listed. After one wait for Postgres (`_stored_keys_published`), every run found and
    every request id; when it fails, or the items answer unread, no memory item, document,
    skill or reported key is listed, `degraded` names `stored_keys_unread` and the
    coverage's gaps name `access_unchecked`."""
    started_s = int(time.time())
    # Each named namespace is checked as a read of its own before the run row is read,
    # so a refusal does not depend on whether the run exists.
    namespaces = await readable_namespaces(input.org, input.namespace, input.namespaces)
    # As `run.get`: the row of a request for the curator's opinions answers as missing,
    # with the coverage a missing run's answer holds, so the two cannot be told apart.
    if is_request_run_id(input.run_id):
        return _no_reliance(input.namespace)
    ch = get_client()
    reported: list[Reported] = []
    misled: set[str] = set()
    likely_used: set[str] = set()
    kept = True
    unverified = False
    if input.request_id:
        label, unverified = await _request_label(input.org, input.namespace, input.request_id)
    else:
        existing = await runs_store.fetch_run(ch, input.org, input.namespace, input.run_id)
        if existing is None:
            return _no_reliance(input.namespace)
        reported = _report(existing)
        stored = _parse_metadata(existing.get("metadata"))
        misled, likely_used = set(_key_list(stored, MISLED)), set(_key_list(stored, LIKELY_USED))
        # A run label is a client's own value, and the stored session run can be a
        # client's too (`session_run_of`): a label chooses which receipts are listed,
        # never whose, inside the namespaces its caller named and may read, and the
        # run's own window. Refused to narrowed tokens, as run.get: a run's receipts
        # name rows other users wrote.
        label = runs_store.run_label(
            str(existing["run_id"]),
            _run_window(existing),
            session_run_of(stored),
        )
        kept = await runs_store.receipts_kept_by(
            ch, input.org, input.namespace, existing["started_at"]
        )
    stored_keys = {k.strip() for k in (*(e.key for e in reported), *misled, *likely_used)}
    if input.keys:
        # Only the items of the keys named are listed, so only their report entries and
        # flags are judged.
        wanted = set(input.keys)
        reported = [entry for entry in reported if entry.key in wanted]
        stored_keys &= {k.strip() for k in wanted}
    # The scopes first, on the request; then the one wait, held until the keys are judged.
    judged = await _keys_judged_in(input.org, namespaces)
    async with AsyncExitStack() as held:
        published, waited = await _stored_keys_published(
            "run.reliance", input.org, namespaces, held
        )
        judged = _judged_as_waited(judged, published, waited)
        receipts = await _served_receipts(
            input,
            namespaces,
            label,
            reported,
            stored_keys,
            judged=judged,
            published=published,
            keys=input.keys,
        )
        served, truncated, served_keys = receipts.items, receipts.truncated, receipts.served_keys
        unread = receipts.unread
        if input.request_id and not served:
            found, every_unread = await _request_found(
                input, namespaces, label, judged=judged, published=published
            )
            unread = unread or every_unread
            if not found:
                if unverified:
                    note_answered_unverified()  # an outage of the grants is no missing request
                return _no_reliance(input.namespace, unread=unread)
    reported = [entry for entry in reported if entry.key.strip() in served_keys]
    misled, likely_used = _served_marks(served_keys, misled, likely_used)
    items = reliance(served, reported, input.namespace)
    content = None
    if input.include_content:
        truncated = truncated or len(items) > run_as_served.CONTENT_ITEMS
        items = items[: run_as_served.CONTENT_ITEMS]
        # A history that holds more of an item than is read (`content.cut`) is a gap of
        # its kind in the coverage. It leaves `truncated` alone: the list holds the
        # item, and `keys` reaches no more of it.
        content = await run_as_served.read_content(
            input.org, input.namespace, items, label, ch, started_s=started_s
        )
    answered = [_reliance_item(item, content) for item in items]
    for item in answered:
        # A report names memory keys of the run's own namespace.
        if item.kind == MEMORY and item.namespace == input.namespace:
            item.misled, item.likely_used = item.key in misled, item.key in likely_used
    return RunRelianceOutput(
        found=True,
        items=answered,
        truncated=truncated,
        coverage=run_as_served.reliance_coverage(
            input.namespace, items, kept=kept, truncated=truncated, content=content, unread=unread
        ),
    )


async def _request_found(
    input: RunRelianceInput,
    namespaces: Sequence[str],
    label: runs_store.ReceiptLabel,
    *,
    judged: Sequence[str],
    published: bool,
) -> tuple[bool, bool]:
    """For a request id whose receipts under the call's `keys` list no item the caller is
    served, whether the request holds one without them, and whether that read's items of
    the judged kinds answer unread (neither without `keys`). A request id of another
    namespace, one that never was, one whose receipts are not the caller's to list, and
    one whose every receipt is of an item the caller is not served hold no receipt here.
    A request whose items the named keys leave out is still found: the label holds who
    may list it."""
    if not input.keys:
        return False, False
    every = await _served_receipts(
        input, namespaces, label, [], frozenset(), judged=judged, published=published, keys=()
    )
    return bool(every.items), every.unread


def _served_marks(
    served_keys: AbstractSet[str], misled: AbstractSet[str], likely_used: AbstractSet[str]
) -> tuple[set[str], set[str]]:
    """The report's `misled` and `likely_used` keys the caller is served."""
    return (
        {k for k in misled if k.strip() in served_keys},
        {k for k in likely_used if k.strip() in served_keys},
    )


class _ServedReceipts(NamedTuple):
    """What `_served_receipts` answers."""

    # The items the caller is served, cut as an answer keeps them.
    items: list[Served]
    # Whether the cut left any out.
    truncated: bool
    # Of the keys the run's row stores, those the caller is served in its namespace.
    served_keys: set[str]
    # Whether the items of the judged kinds and the stored keys answer unread.
    unread: bool


async def _served_receipts(
    input: RunRelianceInput,
    namespaces: Sequence[str],
    label: runs_store.ReceiptLabel,
    reported: Sequence[Reported],
    stored: AbstractSet[str],
    *,
    judged: Sequence[str],
    published: bool,
    keys: Sequence[str],
) -> _ServedReceipts:
    """The items the receipts under `label` name in `namespaces` the caller is served
    (`runs_store.receipted_items`, which sorts the items of `reported` first), cut as an
    answer keeps them (`cut_receipts`), whether that cut any, of `stored`, the keys the
    run's row stores, those the caller is served in the run's namespace, and whether the
    items of the judged kinds (`runs_store.JUDGED_KINDS`) and `stored` answer unread.

    A receipt names an item whoever read it, and a report a key, so an item of a judged
    kind and a stored key are listed only once judged, in one read of each kind of each
    namespace (`_keys_served`): a memory item and a stored key by run.get's rule, in a
    namespace of `judged` (`_keys_judged_in`, then `_judged_as_waited`) while every row
    stored at the key is one the caller reads, and in any other never, so the read takes
    no memory item there; a document and a skill while a read of it finds it for the
    caller. A catch-up position names no stored row and is listed as recorded. The read
    takes up to `STORED_KEYS_JUDGED_MAX` items and the cut follows the judgment, so an
    item left out holds no place in it. After a failed wait for Postgres (not
    `published`), past that bound, and when the judgment answers unread, no item of a
    judged kind and no stored key is listed, and they answer unread (`degraded` names
    `stored_keys_unread`), so the other items listed and `truncated` follow none of them:
    after a failed wait the one read takes catch-up positions alone, a read past the bound
    of items is followed by one that does, and when the judgment answers unread its read
    is kept less those items. The reads are private work and run under no caller-shaped
    row or memory ceiling: the bytes they read include those of the items left out
    (`receipted_items`)."""
    ns = input.namespace
    read = partial(
        runs_store.receipted_items,
        get_client(),
        input.org,
        ns,
        label,
        reported,
        others=namespaces[1:],
        keys=keys,
    )
    items: list[Served] = []
    judging = published
    if judging:
        with private_work(logs_after=True), op_named():
            items = await read(memory_in=judged, limit=STORED_KEYS_JUDGED_MAX)
        if len(items) > STORED_KEYS_JUDGED_MAX:
            degradations.partial("run.reliance", "stored_keys_unread", "past the bound of items")
            judging = False
    served: dict[tuple[str, str], set[str]] | None = None
    if judging:
        asked = _asked_keys(items, judged, ns, stored)
        served = await _keys_served("run.reliance", input.org, asked)
    else:
        unjudged = [k for k in runs_store.RECALLED_KINDS if k not in runs_store.JUDGED_KINDS]
        with private_work(logs_after=True), op_named():
            items = await read(memory_in=[], kinds=unjudged, limit=runs_store.DERIVED_LIMIT)
    kept = served or {}
    listed = [
        i
        for i in items
        if i.kind not in runs_store.JUDGED_KINDS
        or _judged_key(i.kind, i.key) in kept.get((i.kind, i.namespace), ())
    ]
    cut, truncated = runs_store.cut_receipts(listed)
    return _ServedReceipts(cut, truncated, kept.get((MEMORY, ns), set()) & stored, served is None)


def _judged_key(kind: str, key: str) -> str:
    """`key` of an item of `kind` as its judgment takes it: a memory key stripped, as a
    run's report stores it; a document's address and a skill's name whole."""
    return key.strip() if kind == MEMORY else key


def _asked_keys(
    items: Sequence[Served], judged: Sequence[str], ns: str, stored: AbstractSet[str]
) -> dict[tuple[str, str], set[str]]:
    """The keys to judge (`_keys_served`) of each (kind, namespace): those `items` of a
    judged kind name, a memory key only in a namespace of `judged`, the read's, and in
    the run's namespace `ns`, `stored` beside its memory keys. Each namespace of `judged`
    has its memory keys judged, none or some."""
    asked: dict[tuple[str, str], set[str]] = {(MEMORY, n): set() for n in judged}
    for item in items:
        place = (item.kind, item.namespace)
        if item.kind in (DOCUMENT, SKILL) or place in asked:
            asked.setdefault(place, set()).add(_judged_key(item.kind, item.key))
    if ns in judged:
        asked[(MEMORY, ns)] |= stored
    return {place: keys - {""} for place, keys in asked.items()}


async def _request_label(
    org: str, namespace: str, request_id: str
) -> tuple[runs_store.ReceiptLabel, bool]:
    """The receipts of one request as the caller may list them, and whether a check of
    the caller's grant could not be verified, which counts as a refusal. A request id is
    its caller's to choose, so it finds receipts and opens none: a caller who administers
    the namespace is listed every reader's, and any other caller its own, by the rule a
    session's reads hold (`session_reach`, `session_principals`). With authentication
    off the one caller administers every namespace."""
    from server.insights.app.session_receipt import (  # session_receipt imports this module
        session_principals,
    )

    reach = await session_reach(org, [namespace])
    own = await session_principals(org)
    label = runs_store.request_label(request_id, admin=reach.admin, own_subjects=own.subjects)
    return label, reach.unverified


def _no_reliance(namespace: str, *, unread: bool = False) -> RunRelianceOutput:
    """The answer for a run id or a request id the namespace does not hold: the same for
    an id of another namespace, one that never existed and a request whose receipts are
    not the caller's to list, and never complete; `unread` when the memory items were not
    judged (`reliance_coverage`)."""
    return RunRelianceOutput(
        found=False,
        coverage=run_as_served.reliance_coverage(
            namespace, [], kept=True, truncated=False, content=None, unread=unread
        ),
    )


def _reliance_item(item: Reliance, content: run_as_served.Content | None) -> RunRelianceItem:
    """One item of the answer; with `content`, its revisions as the histories hold
    them and what it says now."""
    revisions = [
        RunRelianceRevision(
            versions=[str(v) for v in revision.versions], past_time=revision.past_time
        )
        for revision in item.revisions
    ]
    now = None
    if content is not None:
        revisions = content.revisions.get((item.kind, item.key), revisions)
        now = content.now.get((item.kind, item.key))
    return RunRelianceItem(
        namespace=item.namespace,
        kind=item.kind,
        key=item.key,
        state=item.state,
        revisions=revisions,
        last_served_at=iso_utc_ms(item.last_served),
        reported_version=str(item.reported_version or ""),
        now=now,
    )


# The fields a `run.list` row carries whatever `fields` names: its id, and on a curator
# pass whose figures are withheld the mark that says the zeros are not counted.
_RUN_LIST_ALWAYS: Final = frozenset({"run_id", "counts_withheld"})


def _run_list_filters(input: RunListInput, *, unserved: bool) -> tuple[list[str], dict[str, Any]]:
    """The `WHERE` terms and parameters of `input`'s own filters, all but `served_key`.
    `unserved`: the caller is served no key a run's row stores (`_stored_keys_unserved`),
    so the memory-activity fold reads every run's lists as empty."""
    # The row of a request for the curator's opinions is in no listing and no count.
    where: list[str] = [runs_store.NOT_A_REQUEST]
    params: dict[str, Any] = {}
    if named(input.agent, wildcard=True):
        where.append("agent = {agent:String}")
        params["agent"] = input.agent
    if named(input.session_id, wildcard=True):
        where.append("session_id = {sid:String}")
        params["sid"] = input.session_id
    if input.status:
        where.append("status = {status:String}")
        params["status"] = input.status
    # The memory-activity fold is a filter, not a client-side slice, so `limit` counts
    # visible runs.
    if input.memory_activity == "with":
        where.append(runs_store.MEMORY_ACTIVE_UNSERVED if unserved else runs_store.MEMORY_ACTIVE)
    elif input.memory_activity == "without":
        where.append(runs_store.HOLLOW_UNSERVED if unserved else runs_store.HOLLOW)
    # A grader pages the runs it has not graded yet. A curator pass is not one of them.
    if input.grade == "ungraded":
        where += ["grade = ''", runs_store.NOT_A_CURATOR_ROW]
    elif input.grade == "graded":
        where.append("grade != ''")
    elif input.grade:
        where.append("grade = {grade:String}")
        params["grade"] = input.grade
    # The Runs page's search box: goal, run id or agent, any case.
    q = input.q.strip()
    if q:
        where.append(runs_store.RUN_TEXT_MATCH)
        params["q"] = q
    return where, params


async def handle_run_list(input: RunListInput) -> RunListOutput:
    """A page of a namespace's agent runs and their match count (`total`), filtered and sorted.

    A row's `memories_used`, `used_versions`, `misled`, `likely_used` and `memories_written`
    hold only the keys whose every stored row you read, and none while your labels may hide
    a row of the namespace. They are judged in one read for the page within the op's
    latency budget, after one wait for Postgres; past it, while ClickHouse lags behind
    Postgres or the wait finds Postgres down or its pool busy, or for a page storing more
    than `STORED_KEYS_JUDGED_MAX` distinct keys, they answer empty and `degraded` names
    `stored_keys_unread`, never unjudged. While the wait fails, `memory_activity` and the
    relied-on orders read every run's lists as empty, with the same note. A `served_key`
    is judged before its receipts are read: a memory key by the same rule after the same
    wait, a document after it as run.reliance judges it, and a skill as run.reliance
    judges it with no wait. One you are not served lists no run, as one no run read; one
    not judged (the wait failed, the judgment ran past its time or a key read past its
    ceiling, each with `stored_keys_unread` in `degraded`, or a memory key while your
    labels may hide a row) lists none, and its coverage names an `access_unchecked`
    gap."""
    # Decided before the first read, whatever the page holds: it orders the page too.
    pass_figures = await decide_pass_figures(input.org, input.namespace)
    # The stored lists the fields serve, as `resolve` below projects them: it adds no list.
    lists = _served_lists(frozenset(input.fields) if input.fields else None)
    # One wait for Postgres serves the fold's check, the served key's judgment and the
    # page's judgment alike, held until the lists are judged.
    async with AsyncExitStack() as held:
        published = True
        if lists or _folds_lists(input) or _judges_served_key(input):
            # The wait and the judgment both load the scope over the namespace alone, which
            # the request loads once, so the judgment takes the scope it waited under.
            published, _ = await _stored_keys_published(
                "run.list", input.org, [input.namespace], held
            )
        # A caller served no key a run's row stores folds, orders and counts every run as
        # one whose lists are empty, as its rows answer them, so neither the page, its order
        # nor `total` follows the keys hidden from it. Any other caller's labels hide no row
        # of the namespace and its shadow, so the stored lists serve as they are.
        unserved = await _stored_keys_unserved(input, published)
        where, params = _run_list_filters(input, unserved=unserved)
        order_by: str = input.order_by
        if unserved:
            order_by = runs_store.UNSERVED_ORDERS.get(order_by, order_by)
        ch = get_client()
        coverage = None
        if input.served_key:
            # The runs the item's receipts name, then the list's own filters over them.
            served_runs, cut, unchecked = await _runs_served(input, published)
            where.append("run_id IN {served:Array(String)}")
            params["served"] = served_runs
            coverage = run_as_served.served_runs_coverage(
                input.namespace, cut=cut, unchecked=unchecked
            )
        limit, offset = input.limit, input.offset
        page = runs_store.list_runs(
            ch,
            input.org,
            input.namespace,
            where=where,
            params=params,
            limit=limit,
            offset=offset,
            order_by=order_by,
            pass_figures=pass_figures,
        )
        # The count reads the namespace's runs under FINAL, so it runs only where the page
        # cannot tell the total. The first page counts beside the page, even when the page
        # alone would do.
        total: int | None = None
        if offset == 0:
            rows, total = await asyncio.gather(
                page,
                runs_store.count_runs(ch, input.org, input.namespace, where=where, params=params),
            )
        else:
            rows = await page
            if not rows:
                total = await runs_store.count_runs(
                    ch, input.org, input.namespace, where=where, params=params
                )
            elif len(rows) < limit:
                total = offset + len(rows)

        # The fields the reply carries: a text `fields` leaves out notes no read of its line.
        shown = resolve(RunRow, input.fields, always=_RUN_LIST_ALWAYS)
        read = await per_item.lines_as_read(input.org, rows, per_item.RUN_TEXT, shown=shown)
        runs = [_row_to_model(r) for r in read]
        await hide_store_writes(runs, input.org, input.namespace)
        if not pass_figures:
            withhold_pass_figures(runs)
        # A row leaves out its recalled keys: nothing reads them from run.list, and up to
        # 500 a run would add up to 100,000 keys to the page's judgment below. run.get
        # serves a run's, judged.
        for run in runs:
            run.metadata.pop(RECALLED, None)
        # The keys the rows' reports store and those their closes counted as written, of the
        # lists the fields serve, take the judgment of a run's recalled keys, one statement
        # for the page, within the op's budget. It runs whenever the fields serve such a
        # list, so neither its statements nor its answer while ClickHouse lags tells a page
        # whose keys are hidden from the caller from one that names none; past the budget or
        # the bound the lists answer as unread.
        if lists:
            served = await _page_served(input, _stored_keys(runs, lists), published)
            for run in runs:
                _keep_served(run, served, lists)
    project_rows(runs, RunRow, input.fields, always=_RUN_LIST_ALWAYS)
    out = RunListOutput(runs=runs, total=total, coverage=coverage)
    await _list_private_signals(input, out)
    return out


async def _list_private_signals(input: RunListInput, out: RunListOutput) -> None:
    """Put on each run of `out` what the caller reported on it of their own private notes,
    unless the request names other fields."""
    if input.fields and "private_signals" not in input.fields:
        return
    runs = out.runs
    signals = await _private_signals(
        "run.list", input.org, input.namespace, [run.run_id for run in runs]
    )
    if signals:
        out._team_part = out.model_copy(update={"runs": [run.model_copy() for run in runs]})
        for run in runs:
            run.private_signals = signals.get(run.run_id, [])


async def recent_run_heads(
    ch: Any, *, org: str, namespace: str, agent: str, user_id: str, limit: int
) -> list[dict[str, Any]]:
    """The identity's newest runs (id, session, goal, status, start, duration) for a
    reader outside the run ledger. Agent `*`/`-` drops the agent predicate; user_id
    `-`/empty drops the user predicate."""
    where: list[str] = []
    params: dict[str, Any] = {}
    if named(agent, wildcard=True):
        where.append("agent = {agent:String}")
        params["agent"] = agent
    if named(user_id):
        where.append("user_id = {uid:String}")
        params["uid"] = user_id
    return await runs_store.recent_run_heads(
        ch, org, namespace, where=where, params=params, limit=int(limit)
    )


async def existing_run_ids(org: str, pairs: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """Which of the `(namespace, run_id)` pairs the run ledger still holds, for a reader
    outside the ledger that names runs. It authorizes nothing: the caller decides which
    namespaces its reader may see. A request-shaped id is never held: its row is the
    curator worker's, which no caller reads."""
    named_runs = sorted(p for p in pairs if not is_request_run_id(p[1]))
    return await runs_store.existing_run_ids(get_client(), org, named_runs)


async def sessions_with_runs(org: str, namespace: str, session_ids: list[str]) -> set[str]:
    """Which of `session_ids` hold a run of the namespace that is no curator pass's row,
    for a reader outside the ledger that names sessions. It authorizes nothing: the
    caller decides whether its reader may list the namespace's runs."""
    return await runs_store.sessions_with_runs(get_client(), org, namespace, session_ids)


async def run_goals(org: str, namespace: str, run_ids: list[str]) -> dict[str, str]:
    """The goals of the namespace's runs among `run_ids`, for a reader outside the ledger
    that names its own sessions' runs. It authorizes nothing: the caller reads only runs
    it may see."""
    ids = sorted({r for r in run_ids if named(r)})
    return await runs_store.run_goals(get_client(), org, namespace, ids)


# ---------------------------------------------------------------- curator passes


async def pass_rows(
    org: str, namespaces: Sequence[str], lower: int, limit: int
) -> list[RunLedgerRow]:
    """The curator pass rows of `namespaces` that started at `lower` (epoch seconds) or
    later, newest first (`runs_store.pass_rows`), for a reader outside the run ledger."""
    return await runs_store.pass_rows(get_client(), org, namespaces, lower, limit)


def pass_metadata(row: RunLedgerRow) -> dict[str, Any]:
    """What the pass row `row` says of its pass, as `open_pass` or `close_pass` stored
    it; empty for a metadata that is no JSON object."""
    return _parse_metadata(row.get("metadata"))


async def open_pass(
    org: str, namespace: str, started_s: int, metadata: dict[str, Any]
) -> RunLedgerRow:
    """Write the active row of the curator pass that started in (org, namespace) at
    `started_s`, epoch seconds, and return it. The row is the server's own: filed under
    no user and no session, named by its start, at a version no request path writes."""
    row = _curator_row(org, namespace, pass_run_id(started_s), PASS_GOAL, started_s, metadata)
    await runs_store.insert_runs(get_client(), [row])
    return row


def _curator_row(
    org: str, namespace: str, run_id: str, goal: str, at_s: int, metadata: dict[str, Any]
) -> RunLedgerRow:
    """The active row the curator's worker files under `run_id` for the epoch second
    `at_s`, a pass's or a request's."""
    return {
        "org": org,
        "namespace": namespace,
        "agent": PASS_AGENT,
        "user_id": SENTINEL,
        "session_id": SENTINEL,
        "run_id": run_id,
        "goal": goal,
        "user_request": "",
        "expected_outcome": "",
        "environment": PASS_ENVIRONMENT,
        "model": "",
        "consumer": "",
        "status": "active",
        "started_at": UNIX_EPOCH + timedelta(seconds=at_s),
        "completed_at": None,
        "duration_ms": 0,
        "final_response": "",
        "confidence": 0.0,
        "memories_used": [],
        "used_versions": [],
        "memories_written": [],
        "metadata": _dumps(metadata),
        "version": PASS_VERSION_BASE + time.time_ns(),
    }


async def close_pass(
    row: RunLedgerRow, *, failed: bool, metadata: dict[str, Any], duration_ms: int
) -> None:
    """Write the closing version of the pass row `row`, as `open_pass` returned it or
    `pass_rows` read it: `failed` or `completed`, with `metadata` in place of the row's,
    `duration_ms` as the time it ran and its start plus that time as its end. A pass
    starts at its tick's start, so the clock at the close would also count the work
    the tick did before the pass."""
    duration_ms = max(0, duration_ms)
    closed = RunLedgerRow(**row)
    closed.update(
        {
            "status": "failed" if failed else "completed",
            "completed_at": to_naive_utc(row["started_at"]) + timedelta(milliseconds=duration_ms),
            "duration_ms": duration_ms,
            "metadata": _dumps(metadata),
            "version": PASS_VERSION_BASE + time.time_ns(),
        }
    )
    await runs_store.insert_runs(get_client(), [closed])


# ---------------------------------------------------------------- requests for opinions


async def request_rows(
    org: str, namespaces: Sequence[str], lower: int, each: int
) -> list[RunLedgerRow]:
    """The newest `each` rows of requests for the curator's opinions filed at `lower`
    (epoch seconds) or later in each of `namespaces`, newest first
    (`runs_store.request_rows`), for a reader outside the run ledger."""
    return await runs_store.request_rows(get_client(), org, namespaces, lower, each)


async def open_request(
    org: str, namespace: str, filed_s: int, metadata: dict[str, Any]
) -> RunLedgerRow:
    """Write the active row of the request for opinions filed in (org, namespace) at
    `filed_s`, epoch seconds, and return it: a pass's row under the request's id and
    goal. The caller holds the namespace's curator lease and passes a second later than
    the newest request's, so no request writes onto an id."""
    row = _curator_row(org, namespace, request_run_id(filed_s), REQUEST_GOAL, filed_s, metadata)
    await runs_store.insert_runs(get_client(), [row])
    return row


async def take_request(row: RunLedgerRow, taken_s: int) -> RunLedgerRow:
    """Write the version of the request row `row` that says the worker took it at
    `taken_s`, epoch seconds, and return it: still `active`, its metadata as it was
    with `taken_s` set."""
    taken = RunLedgerRow(**row)
    taken.update(
        {
            "metadata": _dumps({**_parse_metadata(row.get("metadata")), "taken_s": taken_s}),
            "version": PASS_VERSION_BASE + time.time_ns(),
        }
    )
    await runs_store.insert_runs(get_client(), [taken])
    return taken


async def close_request(row: RunLedgerRow, *, failed: bool, metadata: dict[str, Any]) -> None:
    """Write the closing version of the request row `row`, as `close_pass` closes a
    pass's: `failed` or `completed`, with `metadata` in place of the row's and the time
    since its filing. No read of runs serves a request's row."""
    ran = _now() - to_naive_utc(row["started_at"])
    await close_pass(
        row, failed=failed, metadata=metadata, duration_ms=int(ran.total_seconds() * 1000)
    )


async def run_tally(org: str, namespace: str) -> tuple[int, datetime | None]:
    """How many runs the namespace holds inside the request's read scope, and the
    newest start."""
    return await runs_store.run_tally(get_client(), org, namespace, scope=request_scope())
